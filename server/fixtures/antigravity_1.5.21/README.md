# Antigravity CLI 1.5.21 receipt exports

- `receipt_records.json` contains five `USER_EXPLICIT` records from real 1.5.21 runs in private tmux servers. In round 1, the small tab paste ran at 32 columns and the 4,364-byte plain paste ran at 120 columns.
- The round 2 captures keep literal tabs in the export and native database. Step 4 ran at 32 columns with 4,456 bytes and 70 tabs in the native input. Steps 10 and 12 ran at 120 columns with 141 and 30 tabs. The small round 1 paste stores four spaces in place of the tab.
- `receipt_prompts.json` contains the corresponding synthetic input text. The two cut records keep 2,048 bytes at each end of the wrapped input and insert a byte-count marker.
- The capture replaces metadata values with padding of the same byte length. Prompt text, markers, step numbers and UTC `Z` timestamps retain their recorded format.
- The native conversation SQLite database retains the full input. Its `steps` row stores the timestamp in metadata field 1 and the full input in step field 19, field 2. The server test creates a small fixture database with those fields. It contains only the synthetic prompts and test metadata.
