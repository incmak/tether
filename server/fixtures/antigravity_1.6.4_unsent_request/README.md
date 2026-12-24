# Antigravity 1.6.4 with an unsent review request

Captured on 24 Dec 2026 on a private tmux server (`capture-pane -p -e -J`), in a trusted scratch folder (B1688). A review
request was sent through `server.review_send`, and the sending process got SIGTERM after the paste and before Enter. The
folders and the account email are replaced at the same width.

- `request_60x45`, `request_120x45`: the file pointer that the stopped process left in the input box.
- `typed_after_60x45`: the same, and then someone typed " and more" after it.
- `sent_60x45`: after the fix. One Ctrl+E and Ctrl+U emptied the box, and the new request was sent.
