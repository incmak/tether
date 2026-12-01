# Antigravity CLI 1.5.21 receipt exports

- `receipt_records.json` contains two `USER_EXPLICIT` records from a real 1.5.21 run in a private tmux server. The multiline tab prompt ran at 32 columns. The 4,364-byte prompt ran at 120 columns.
- `receipt_prompts.json` contains the corresponding synthetic input text. The tab record stores four spaces in place of the tab. The long record keeps 2,048 bytes at each end of the wrapped input and inserts a byte-count marker.
- The capture replaces metadata values with padding of the same byte length. Prompt text, markers, step numbers and UTC `Z` timestamps retain their recorded format.
- The native conversation SQLite database retains the full input. Its `steps` row stores the timestamp in metadata field 1 and the full input in step field 19, field 2. The server test creates a small fixture database with those fields. It contains only the synthetic prompts and test metadata.
