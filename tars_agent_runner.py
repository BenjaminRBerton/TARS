#!/usr/bin/env python3
"""
TARS Agent Runner - Standalone process for TARS Agent
Runs independently of the GUI to allow separate Ingescape agent registration
"""

import signal
import sys
import os
import time
import threading
import ast
import inspect
import re
from pathlib import Path
import soundfile as sf
import sounddevice as sd

# Add project root to path
project_root = Path(__file__).parent
sys.path.insert(0, str(project_root))

from Core.agent import TarsAgent
import platform

# Choose sensible default network device name depending on host OS
if platform.system() == "Linux":
    DEFAULT_DEVICE = "wlp0s20f3"
elif platform.system() == "Windows":
    DEFAULT_DEVICE = "Wi-Fi"
else:
    DEFAULT_DEVICE = "wlps"

# Global agent instance for signal handling
tars_agent = None
is_interrupted = False


# ---------------------------------------------------------------------------
# Transition-kind inference
# Determines whether the outgoing transition condition, evaluated for the
# current autonomy_role, resolves to only is_acked() ("waiting") or requires
# a real environmental/sensor check ("sensing").
# ---------------------------------------------------------------------------

def _expr_is_acked_only(expr: str) -> bool:
    """Return True if *expr* contains only is_acked() and/or allow_transition()."""
    cleaned = re.sub(r'self\.is_acked\s*\(\s*\)', '', expr)
    cleaned = re.sub(r'self\.allow_transition\s*\(\s*\)', '', cleaned)
    cleaned = re.sub(r'\b(?:and|or|not|if|else)\b', '', cleaned)
    # Any remaining `word(` means a real sensor/check function — do NOT strip
    # parentheses before this check, otherwise the search always misses.
    return not bool(re.search(r'\w+\s*\(', cleaned))


def _extract_ternary_true_expr(body: str):
    """
    Extract the true-expression from a Python ternary  TRUE_EXPR if COND else FALSE_EXPR.
    Returns the substring before the first top-level ' if ', or None if not found.
    """
    depth = 0
    for i, ch in enumerate(body):
        if ch in '([':
            depth += 1
        elif ch in ')]':
            depth -= 1
        elif depth == 0 and body[i:i + 4] == ' if ':
            return body[:i].strip()
    return None


def _role_satisfies_if_branch(body: str, role) -> bool:
    """
    Return True if *role* would evaluate the "if" (true) branch of the ternary
    in *body*, i.e. the autonomy_role check in the lambda is True for this role.
    """
    if role == "performer":
        if '== "performer"' in body or "== 'performer'" in body:
            return True
        if '"performer", "supporter"' in body or '"supporter", "performer"' in body:
            return True
    if role == "supporter":
        if '== "supporter"' in body or "== 'supporter'" in body:
            return True
        if '"performer", "supporter"' in body or '"supporter", "performer"' in body:
            return True
    return False


def _classify_condition_source(src: str, role) -> str:
    """
    Given the raw source text of a transition condition and the current
    autonomy_role, return 'waiting' or 'sensing'.
    """
    # Collapse multi-line / indentation noise
    body_line = ' '.join(src.split())

    # Strip everything up to 'lambda:'
    m = re.search(r'lambda\s*:\s*(.*)', body_line)
    if not m:
        return "waiting"
    body = m.group(1).strip().rstrip(',').rstrip(')')

    # No autonomy_role branching — evaluate the whole expression
    if 'autonomy_role' not in body:
        return _classify_expr(body)

    # Role does NOT satisfy the if-condition → else branch applies.
    # In every pattern used in this codebase the else branch is self.is_acked().
    if not _role_satisfies_if_branch(body, role):
        return "waiting"

    # Role takes the if-branch — extract the true-expression and analyse it
    true_expr = _extract_ternary_true_expr(body)
    if true_expr is None:
        # No top-level ternary found: 'autonomy_role' appears inside data lookups
        # (e.g. self.states[...].autonomy_role == "x") rather than as a ternary
        # guard.  Classify the whole body expression directly.
        return _classify_expr(body)
    return _classify_expr(true_expr)


def _classify_expr(expr: str) -> str:
    """Return 'waiting', 'sensing', or 'sensing_ack' for a single expression.

    - 'waiting'     : only is_acked / allow_transition
    - 'sensing_ack' : a real sensor function AND is_acked() as a fallback
    - 'sensing'     : a real sensor function with no is_acked() fallback
    """
    if _expr_is_acked_only(expr):
        return "waiting"
    has_acked = bool(
        re.search(r'self\.is_acked\s*\(', expr)
        or re.search(r'self\.allow_transition\s*\(', expr)
    )
    return "sensing_ack" if has_acked else "sensing"


def determine_transition_kind(agent, state) -> str:
    """
    Return 'waiting' if the only way out of *state* (for its current
    autonomy_role) is pilot acknowledgment (is_acked), or 'sensing' if TARS
    must poll an environmental condition.
    """
    if agent is None:
        return "waiting"

    role = state.autonomy_role

    for transition in agent.fsm.transitions:
        if transition is None or transition.from_state is not state:
            continue

        condition = transition.condition

        # Direct bound-method references (not wrapped in a lambda)
        if condition is agent.is_acked or condition is agent.allow_transition:
            return "waiting"

        # Lambda / other callable — inspect source
        try:
            src = inspect.getsource(condition).strip()
        except (OSError, TypeError):
            # Cannot inspect: conservative — performers/supporters get 'sensing'
            return "sensing" if role in ("performer", "supporter") else "waiting"

        # Some conditions branch on another task's role (e.g. rudder trim
        # branches on SET SPD MODE). Use that role for CHECK visibility too.
        role_reference = re.search(r'self\.states\[(\([^\]]+\))\]\.autonomy_role', src)
        if role_reference:
            try:
                key = ast.literal_eval(role_reference.group(1))
                role = agent.states[key].autonomy_role
            except (ValueError, SyntaxError, KeyError, AttributeError):
                pass

        return _classify_condition_source(src, role)

    return "waiting"

def signal_handler(sig, frame):
    """Handle Ctrl+C gracefully"""
    global is_interrupted, tars_agent
    print("\n🛑 TARS Agent interrupted by user (Ctrl+C)")
    is_interrupted = True
    if tars_agent:
        tars_agent.is_interrupted = True

def main():
    global tars_agent, is_interrupted
    
    print("==================================================")
    print("Starting TARS Agent (Standalone Process)")
    print("==================================================")
    
    # Parse command-line arguments
    agent_name = "TARS Agent"
    device = DEFAULT_DEVICE
    port = 5670
    verbose = False
    
    if len(sys.argv) > 1:
        device = sys.argv[1]
    if len(sys.argv) > 2:
        port = int(sys.argv[2])
    if len(sys.argv) > 3:
        agent_name = sys.argv[3]
    if len(sys.argv) > 4:
        verbose = sys.argv[4].lower() in ('true', '1', 'yes')
    
    # Set up signal handler for graceful shutdown
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    
    # Create and start TARS Agent
    tars_agent = TarsAgent(
        agent_name=agent_name,
        device=device,
        port=port,
        verbose=verbose
    )
    
    print(f"📡 Starting TARS Agent on {device}:{port}")
    tars_agent.start()
    
    print("✅ TARS Agent is running. Press Ctrl+C to exit.")
    
    # Create FSMWorker to run the FSM
    from Core.fsm_worker import FSMWorker as FSMWorkerCore
    import threading
    
    # Set up threading events for FSM synchronization
    countdown_event = threading.Event()
    countdown_event.set()  # Initially set (no countdown in progress)
    tars_agent.countdown_completion_event = countdown_event
    
    tts_event = threading.Event()
    tts_event.set()  # Initially set (no TTS in progress)
    tars_agent.tts_completion_event = tts_event

    # Set up observer for TTS speaking status from TTS agent
    import ingescape as igs
    
    def on_tts_speaking_changed(ioType, name, valueType, value, myData):
        """Called when TTS agent's is_speaking output changes"""
        if tars_agent is None or tars_agent._reset_requested.is_set():
            return
            
        # Track when TTS speaking transitions from True to False
        was_speaking = tars_agent.tts_speaking_before
        is_speaking = value
        
        tars_agent.tts_speaking_before = is_speaking
        
        # If transitioned from speaking to not speaking, signal completion
        if was_speaking and not is_speaking:
            print(f"📥 TTS finished (detected via Ingescape)")
            if tars_agent.tts_completion_event:
                tars_agent.tts_completion_event.set()
    
    igs.observe_input("tts_is_speaking", on_tts_speaking_changed, None)
    
    # Set up FSM worker callbacks to publish via Ingescape
    def on_state_changed(state):
        """Publish state change via Ingescape"""
        from Core.message_protocol import encode_state_to_json
        import ingescape as igs
        
        transition_kind = determine_transition_kind(tars_agent, state)
        tars_agent.publish_state(state, transition_kind=transition_kind)
        if not tars_agent._reset_requested.is_set():
            tars_agent._best_effort(tars_agent._play_sound_async, "swipe_sfx.mp3")
        print(f"Published current_state: {state.procedure} - {state.task_object}")

    def on_action_about_to_fire(state):
        """Publish action about to fire notification via Ingescape"""
        from Core.message_protocol import encode_state_to_json
        try:
            # Determine transition condition kind: 'waiting' if the only exit is
            # is_acked() for the current autonomy_role, else 'sensing'.
            transition_kind = determine_transition_kind(tars_agent, state)
            
            state_json = encode_state_to_json(state, transition_kind=transition_kind)
            import ingescape as igs
            igs.output_set_string("action_about_to_fire", state_json)
            print(f"📤 Published action about to fire: {state.procedure} - {state.task_object} (transition_kind={transition_kind})")
        except Exception as e:
            print(f"Error publishing action about to fire: {e}")
    
    # Start FSM worker in background thread  
    fsm_worker = getattr(tars_agent, "fsm_worker", None) or FSMWorkerCore(tars_agent)
    fsm_worker.set_state_changed_callback(on_state_changed)
    fsm_worker.set_action_about_to_fire_callback(on_action_about_to_fire)
    
    # Store fsm_worker reference on agent for task cancellation
    tars_agent.fsm_worker = fsm_worker
    
    tars_agent.publish_idle_state()

    fsm_thread = fsm_worker.start()
    print("✅ FSM Worker started in background thread")
    
    # Keep the process alive
    next_trim_heartbeat = 0.0
    try:
        while not is_interrupted:
            now = time.monotonic()
            if now >= next_trim_heartbeat:
                igs.output_set_impulsion("rudder_trim_heartbeat")
                next_trim_heartbeat = now + 0.5
            if tars_agent._reset_requested.is_set():
                fsm_worker.start()  # Recover a worker that stopped just as a command arrived.
            time.sleep(0.1)
    except KeyboardInterrupt:
        print("\n🛑 TARS Agent shutting down...")
    finally:
        igs.output_set_impulsion("rudder_trim_stop")
    
    print("👋 TARS Agent stopped")
    return 0

if __name__ == "__main__":
    sys.exit(main())
