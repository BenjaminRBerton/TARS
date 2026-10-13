"""
FSM Worker
Handles Finite State Machine execution in a separate thread
Manages state transitions, condition monitoring, and action execution
"""

import time
import threading
import traceback
from typing import Callable, Optional, Dict, Any, TYPE_CHECKING

try:
    import ingescape as igs
except ImportError:
    igs = None

if TYPE_CHECKING:
    from Core.agent import TarsAgent

class FSMWorker:
    """
    Worker class for FSM execution
    Uses callback pattern instead of Qt Signals for decoupling from UI framework
    """
    
    def __init__(self, agent: 'TarsAgent'):
        """
        Initialize FSM Worker
        
        Args:
            agent: TarsAgent instance containing the FSM
        """
        if not hasattr(self, "_lifecycle_lock"):
            self._lifecycle_lock = threading.RLock()
            self._run_lock = threading.Lock()
            self._thread = None
        self.agent = agent
        self.current_state = None
        
        # Performance monitoring
        self.performance_metrics = {}
        self.loop_count = 0
        self.last_performance_report = time.perf_counter()
        
        # Action inhibition flag
        self.skip_current_action = False
        
        # Override flag - when True, force next transition regardless of conditions
        self.force_override = False
        
        # Flag to prevent double-trigger from task_override + next_step
        self.override_in_progress = False
        
        # Control flags
        self.should_stop = False
        
        # Track task_acked state for detecting check button presses
        self.last_task_acked_state = False
        
        # Callbacks for UI updates (replaces Qt Signals)
        self._state_changed_callback: Optional[Callable] = None
        self._action_about_to_fire_callback: Optional[Callable] = None
    
    # Callback registration methods
    def set_state_changed_callback(self, callback: Callable[[Any], None]):
        """Register callback for state changes"""
        self._state_changed_callback = callback
    
    def set_action_about_to_fire_callback(self, callback: Callable[[Any], None]):
        """Register callback for action about to fire"""
        self._action_about_to_fire_callback = callback
    
    # Performance monitoring
    def start_performance_timer(self, action_name: str) -> float:
        """Start timing for a specific action"""
        return time.perf_counter()

    def stop_performance_timer(self, action_name: str, start_time: float) -> float:
        """Stop timing and record the result"""
        elapsed = time.perf_counter() - start_time
        if action_name not in self.performance_metrics:
            self.performance_metrics[action_name] = []
        self.performance_metrics[action_name].append(elapsed)
        return elapsed

    def print_performance_report(self):
        """Print performance report every 10 seconds"""
        print(f"\n=== FSM Performance Report (Loops: {self.loop_count}) ===")
        for action, times in self.performance_metrics.items():
            if times:
                avg_time = sum(times) / len(times)
                print(f"{action}: avg={avg_time*1000:.2f}ms, count={len(times)}, min={min(times)*1000:.2f}ms, max={max(times)*1000:.2f}ms")
        
        # Reset counters
        self.performance_metrics.clear()
        self.loop_count = 0
    
    def cancel_current_action(self):
        """Cancel/skip the current action execution"""
        self.skip_current_action = True
    
    def stop(self):
        """Stop the FSM worker loop"""
        self.should_stop = True

    def start(self):
        """Start or recover the worker without creating duplicate execution loops."""
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return self._thread
            self.should_stop = False
            self._thread = threading.Thread(target=self.run, daemon=True, name='FSMWorker')
            self._thread.start()
            return self._thread

    def run(self):
        from Core.agent import SessionReset
        if not self._run_lock.acquire(blocking=False):
            return
        with self._lifecycle_lock:
            self._thread = threading.current_thread()
        try:
            while True:
                try:
                    if self.agent._reset_requested.is_set():
                        self._process_controls()
                    if self.should_stop or self.agent.is_interrupted:
                        return
                    self._run_session()
                except SessionReset:
                    continue
                except Exception:
                    # A bad sensor value/callback must not permanently disable reset.
                    traceback.print_exc()
                    time.sleep(0.05)
        finally:
            self._run_lock.release()

    def _notify_state(self):
        if self._state_changed_callback:
            self._state_changed_callback(self.agent.fsm.current_state)
        else:
            self.agent.publish_state(self.agent.fsm.current_state)

    def _process_controls(self):
        agent = self.agent
        incoming = None
        notify_jump = False
        # Wait outside the bus callback; old actions must finish before new state.
        with agent._input_lock:
            for thread in agent._session_threads:
                thread.join()
            agent._session_threads.clear()
            while True:
                with agent._control_lock:
                    if not agent._control_queue:
                        agent.atc_stop_event.clear()
                        agent._reset_requested.clear()
                        break
                    kind, key = agent._control_queue.popleft()
                incoming = None
                notify_jump = False
                if kind == 'reset':
                    agent._complete_reset()
                    continue
                target = agent.states.get(key)
                if target is None:
                    print(f'Jump target no longer exists after reset: {key}')
                    continue
                agent.fsm.state_history.append(agent.fsm.current_state)
                agent.fsm.current_state = target
                self.current_state = target
                agent.task_acked[0] = False
                agent.task_approval_status[0] = 0
                agent.follow_vectors_status[0] = 0
                agent.engine_fire_switch_pressed = False
                agent.popup_active = False
                agent._wind_edit_opened = False
                if target.procedure == "IDLE":
                    agent.is_on_off[0] = False
                self.force_override = self.override_in_progress = False
                self.skip_current_action = self.last_task_acked_state = False
                incoming = next((t for t in agent.fsm.transitions if t.to_state == target), None)
                if agent.countdown_completion_event is not None:
                    agent.countdown_completion_event.clear()
                agent._best_effort(igs.output_set_impulsion, 'tts_stop')
                agent._best_effort(igs.output_set_impulsion, 'tts_unmute')
                notify_jump = True
        # Publish first and release the input lock before any action can wait for input.
        agent._check_reset()
        if notify_jump:
            self._notify_state()
        agent._check_reset()
        if incoming is not None:
            if incoming.transition_action:
                incoming.transition_action()
            agent._check_reset()
            self._execute_action(incoming)

    def _run_session(self):
        """
        Main FSM execution loop
        This method runs continuously until stopped
        """
        fsm = self.agent.fsm
        
        while not self.should_stop and not self.agent.is_interrupted:
            self.agent._check_reset()
            # Performance monitoring
            self.loop_count += 1
            current_time = time.perf_counter()
            
            # Print performance report every 10 seconds
            if current_time - self.last_performance_report >= 10.0:
                #self.print_performance_report()
                self.last_performance_report = current_time

            # Check transitions with performance timing
            transition_start = self.start_performance_timer("transition_check")
            transition_found = False
            
            for t in fsm.transitions:
                if t is None:  # Skip None transitions
                    continue
                if t.from_state == fsm.current_state:
                    # BASELINE mode: block cross-procedure transitions
                    # When autonomy_role is None/"" on BOTH sides, pilot must switch procedures manually via tab
                    # If either state has an autonomy_role, TARS is involved and the transition is allowed
                    if (not self.force_override
                            and t.from_state.procedure != t.to_state.procedure
                            and not t.from_state.autonomy_role
                            and not t.to_state.autonomy_role
                            and t.from_state.procedure not in ('IDLE', 'FINISHED')
                            and t.to_state.procedure not in ('IDLE', 'FINISHED')):
                        continue

                    # Time the condition check
                    condition_start = self.start_performance_timer("condition_check")
                    try:
                        condition_result = t.condition()
                    except Exception:
                        self.agent._check_reset()
                        traceback.print_exc()
                        condition_result = False
                    condition_time = self.stop_performance_timer("condition_check", condition_start)
                    
                    # Log slow conditions
                    if condition_time > 0.1:  # 100ms threshold
                        print(f"WARNING: Slow condition check for {t.from_state.procedure} {t.from_state.task_object} {t.from_state.value} -> {t.to_state.procedure} {t.to_state.task_object} {t.to_state.value}: {condition_time*1000:.2f}ms")
                    
                    self.agent._check_reset()
                    if condition_result or self.force_override:
                        is_override = self.force_override
                        if is_override:
                            self.force_override = False
                            self.override_in_progress = False  # Clear the flag
                            print(f"⚡ Override: forcing transition regardless of conditions")
                        # State transition
                        transition_time = self.stop_performance_timer("transition_check", transition_start)
                        print(f"State transition: {fsm.current_state.procedure} {fsm.current_state.task_object} {fsm.current_state.value} -> {t.to_state.procedure} {t.to_state.task_object} {t.to_state.value} (check took {transition_time*1000:.2f}ms)")
                        
                        # === Execute transition_action IMMEDIATELY (before state change, no delays) ===
                        if hasattr(t, 'transition_action') and t.transition_action and not getattr(t, 'action_performed', False):
                            print(f"⚡ Executing transition_action (immediate)")
                            trans_action_start = self.start_performance_timer("transition_action")
                            try:
                                t.transition_action()
                            except Exception as e:
                                self.agent._check_reset()
                                print(f"ERROR in transition_action: {e}")
                                traceback.print_exc()
                            trans_action_time = self.stop_performance_timer("transition_action", trans_action_start)
                            print(f"  → transition_action took {trans_action_time*1000:.2f}ms")
                            
                            # Output timing to Ingescape
                            if igs is not None:
                                try:
                                    igs.output_set_string("action_time", f"transition_action:{trans_action_time*1000:.2f}")
                                except Exception as e:
                                    self.agent._check_reset()
                                    print(f"Error setting action_time output: {e}")
                        
                        self.agent._check_reset()
                        # Change state
                        fsm.state_history.append(fsm.current_state)
                        fsm.current_state = t.to_state
                        self.current_state = fsm.current_state
                        
                        # Reset acknowledgment and approval flags after successful transition
                        # This prevents conditions from being stuck True across multiple states
                        if hasattr(self.agent, 'task_acked'):
                            self.agent.task_acked[0] = False
                        if hasattr(self.agent, 'engine_fire_switch_pressed'):
                            self.agent.engine_fire_switch_pressed = False
                        
                        # Reset single approval flag (consumed by the transition)
                        if hasattr(self.agent, 'task_approval_status'):
                            from Core.agent import ApprovalStatus
                            self.agent.task_approval_status[0] = ApprovalStatus.NOT_ANSWERED
                        
                        if self.agent.countdown_completion_event is not None:
                            self.agent.countdown_completion_event.clear()
                        self._notify_state()
                        
                        self._execute_action(t)

                        # Reset action_performed flag for next use
                        if hasattr(t, 'action_performed'):
                            t.action_performed = False

                        transition_found = True
                        break
            
            if not transition_found:
                self.stop_performance_timer("transition_check", transition_start)
                
                # Check if user just pressed "check" but conditions not satisfied
                current_acked = self.agent.task_acked[0] if hasattr(self.agent, 'task_acked') else False
                
                if current_acked and not self.last_task_acked_state:
                    # User just pressed check! But we didn't transition - conditions not satisfied
                    self._handle_failed_acknowledgment(fsm.current_state)
                
                self.last_task_acked_state = current_acked
            
            # Small sleep to prevent tight loop (allows other operations to run)
            self.agent._sleep(0.05)  # 50ms sleep = 20 checks per second
            
    def _execute_action(self, t):
        # === Only handle delays if there's an action ===
        if t.action:
            # Wait before action - use agent's event for synchronization
            delay = self.get_delay_before_action(self.agent.fsm.current_state)
            if delay > 0:
                print(f"⏳ Waiting {delay}s before action (delay_before_action)")
                if igs is not None:
                    try:
                        igs.output_set_string("action_time", f"delay_before_action:{delay*1000:.2f}")
                    except Exception as e:
                        self.agent._check_reset()
                        print(f"Error setting action_time output: {e}")
                # Use agent's countdown event for waiting
                if hasattr(self.agent, 'countdown_completion_event') and self.agent.countdown_completion_event is not None:
                    self.agent._wait_event(self.agent.countdown_completion_event, delay + 2)
                else:
                    # Fallback to simple sleep
                    self.agent._sleep(delay)

            self.agent._check_reset()
            # Only emit callback if action is not being skipped
            if not self.skip_current_action:
                # Notify right before action fires (after countdown completes)
                if self._action_about_to_fire_callback:
                    self._action_about_to_fire_callback(self.agent.fsm.current_state)

            # Check if action should be skipped (user cancelled)
            if self.skip_current_action:
                print(f"⏭️ Skipping action for {self.agent.fsm.current_state.task_object} - user reclaimed task")
                self.skip_current_action = False  # Reset flag
                action_result = False  # No TTS to wait for
            else:
                print(f"🎬 Executing action (with delays)")
                action_start = self.start_performance_timer("action_execution")
                try:
                    action_result = t.action()
                except Exception as e:
                    self.agent._check_reset()
                    print(f"ERROR in action: {e}")
                    traceback.print_exc()
                    action_result = False
                action_time = self.stop_performance_timer("action_execution", action_start)
                print(f"  → action took {action_time*1000:.2f}ms")
                if igs is not None:
                    try:
                        igs.output_set_string("action_time", f"action:{action_time*1000:.2f}")
                    except Exception as e:
                        self.agent._check_reset()
                        print(f"Error setting action_time output: {e}")

            self.agent._check_reset()
            # If it was a speech action, wait for TTS to complete
            if action_result is True and self.agent.tts_completion_event:
                print(f"⏳ Waiting for TTS to complete...")
                wait_start = time.time()
                self.agent._wait_event(self.agent.tts_completion_event, 30)  # Block until TTS finishes (30s max)
                wait_time = time.time() - wait_start
                print(f"✅ TTS completed after {wait_time:.2f}s")
                if igs is not None:
                    try:
                        igs.output_set_string("action_time", f"tts_time:{wait_time*1000:.2f}")
                    except Exception as e:
                        self.agent._check_reset()
                        print(f"Error setting action_time output: {e}")

            self.agent._check_reset()
            # Wait after action
            delay = self.get_delay_after_action(self.agent.fsm.current_state)
            if delay and delay > 0:
                print(f"⏳ Waiting {delay}s after action (delay_after_action)")
                self.agent._sleep(delay + 0.2)  # + 0.2 delay for UI
                if igs is not None:
                    try:
                        igs.output_set_string("action_time", f"delay_after_action:{delay*1000:.2f}")
                    except Exception as e:
                        self.agent._check_reset()
                        print(f"Error setting action_time output: {e}")


    def _handle_failed_acknowledgment(self, current_state):
        """
        Called when user presses check but transition condition is not satisfied.
        Analyzes the transition condition and sends feedback to user.
        """
        fsm = self.agent.fsm
        
        # Find the expected transition from current state
        expected_transition = None
        for t in fsm.transitions:
            if t is None:  # Skip None transitions
                continue
            if t.from_state == current_state:
                expected_transition = t
                break
        
        if not expected_transition:
            return  # No transition defined, nothing to check
        
        # Check if to_state has a condition_function defined
        to_state = expected_transition.to_state
        
        try:
            if to_state.condition_function:
                # Try to evaluate the condition function
                condition_func = getattr(self.agent, to_state.condition_function, None)
                if condition_func:
                    try:
                        condition_result = condition_func()
                        if not condition_result:
                            # Found it! The condition function is not satisfied
                            # Format condition name nicely for user
                            condition_name = to_state.condition_function.replace('is_', '').replace('_', ' ')
                            message = f"Cannot proceed: {condition_name} not satisfied yet."
                            self._send_interaction_message(message, enable_override=True)
                            print(f"ℹ️  User checked but condition '{to_state.condition_function}' = False")
                            return
                    except Exception as e:
                        print(f"Error evaluating condition {to_state.condition_function}: {e}")
            
            # Generic message if we can't determine specific condition
            message = "Task acknowledged, but transition conditions not yet satisfied. Please verify requirements."
            self._send_interaction_message(message, enable_override=True)
            print(f"ℹ️  User checked but conditions not satisfied for transition")
            
        except Exception as e:
            print(f"Error in _handle_failed_acknowledgment: {e}")
    
    def _send_interaction_message(self, message: str, enable_override: bool = False):
        """Send interaction message to GUI via Ingescape"""
        try:
            from Core.message_protocol import create_interaction_message
            import ingescape as igs
            
            # When override is enabled, show OVERRIDE button in interaction panel
            if enable_override:
                extra_data = {"enable_override": True}
                msg = create_interaction_message("", message, left_button="OVERRIDE", extra_data=extra_data)
            else:
                msg = create_interaction_message("", message)
            igs.output_set_string("interaction_message", msg)
        except Exception as e:
            print(f"Error sending interaction message: {e}")
    
    def get_delay_before_action(self, state) -> float:
        """Get delay before action from state"""
        delay = getattr(state, "delay_before_action", 0)
        if delay is None:
            delay = 0
        elif isinstance(delay, str):
            if delay.lower() in ['is_acked', 'is_sensed']:
                # Acknowledgment-based or condition-based waiting
                delay = 0
            else:
                try:
                    delay = float(delay)
                except ValueError:
                    delay = 0
        if delay and delay > 0:
            print(f"waiting for {delay} seconds before executing action for state ({state.procedure}, {state.task_object}, {state.value})")
        return delay
    
    def get_delay_after_action(self, state) -> float:
        """Get delay after action from state"""
        delay = getattr(state, "delay_after_action", 0)
        if delay is None:
            delay = 0
        elif isinstance(delay, str):
            if delay.lower() in ['is_acked', 'is_sensed']:
                # Acknowledgment-based or condition-based waiting
                delay = 0
            else:
                try:
                    delay = float(delay)
                except ValueError:
                    delay = 0
        if delay and delay > 0:
            print(f"waiting for {delay} seconds after executing action for state ({state.procedure}, {state.task_object}, {state.value})")
        return delay
