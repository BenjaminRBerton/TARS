"""Editable load_csv input -> participant export mapping.

Inputs follow participant order, not export date order. P19 has no export,
so input "18" selects P20. Keep existing keys stable when adding exports.
Explicit CSV filenames and condition names are also accepted by the agent.
"""

PARTICIPANT_CSV_MAPPING = {
    "1": "P02_20260413_163511_briefing_export.csv",
    "2": "P03_20260414_115640_briefing_export.csv",
    "3": "P04_20260414_151455_briefing_export.csv",
    "4": "P05_20260415_160354_briefing_export.csv",
    "5": "P06_20260418_120231_briefing_export.csv",
    "6": "P07_20260418_153028_briefing_export.csv",
    "7": "P08_20260419_161226_briefing_export.csv",
    "8": "P09_20260422_163007_briefing_export.csv",
    "9": "P10_20260423_110812_briefing_export.csv",
    "10": "P11_20260424_121306_briefing_export.csv",
    "11": "P12_20260425_160125_briefing_export.csv",
    "12": "P13_20260427_142719_briefing_export.csv",
    "13": "P14_20260527_163040_briefing_export.csv",
    "14": "P15_20260524_151115_briefing_export.csv",
    "15": "P16_20260506_151529_briefing_export.csv",
    "16": "P17_20260507_114636_briefing_export.csv",
    "17": "P18_20260514_174207_briefing_export.csv",
    "18": "P20_20260520_110844_briefing_export.csv",
}
