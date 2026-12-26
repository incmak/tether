# Antigravity URL access captures

The captures use Antigravity CLI 1.5.32 (auto mode, Gemini 4 Neon) on a private tmux server (`capture-pane -p -e`),
in a trusted scratch folder with Tether's `tether_browser` MCP server, whose tools agy's settings allow. The agent was
asked to open a URL with `browser_navigate` or `browser_tabs`.
They replace the folder with `/workspace/agyrun` and the account email with `user@example.com`.
In the banner both replacements are padded to the original width. In other rows they are not.
The terminal file links (OSC 8) are removed; their visible text stays.

agy asks "Allow access to this URL?" under the `Browser action` title, a rule and the host, with six rows:

1. `Yes, allow access`
2. `Yes, and always allow access to 'HOST' in this conversation`
3. `Yes, and always allow access to 'HOST' (Persist to settings.json)`
4. `No, deny access`
5. `No, and always deny access to 'HOST' in this conversation`
6. `No, and always deny access to 'HOST' (Persist to settings.json)`

The host row is not the whole URL. agy shows the registrable domain in lower case without the port, an
internationalized name as `xn--...`, and the port only after an IP address or `localhost`.

- `url_120` and `url_50`: `https://example.com`, row 1 selected. At 50 columns rows 2, 3, 5 and 6 wrap at the left edge.
- `url_row4_50` and `url_row6_50`: the same chooser after Down 3 and Down 5 times.
- `url_review_120`: the footer ends with ` · ctrl+r Review` while agy has an artifact to review.
- `url_port_120`: `http://127.0.0.1:9/Path?q=1`, shown as `127.0.0.1:9`.
- `url_subdomain_120`: `https://WWW.EXAMPLE.com:8443/a?x=1`, shown as `example.com`.
- `url_idn_120`: `https://bücher.example/`, shown as `xn--bcher-kva.example`.
- `url_tabs_120`: `browser_tabs` with `https://www.bbc.co.uk/news`, shown as `bbc.co.uk`.
- `url_short_120x14`: a 14-row pane. agy drops the title, so Tether keeps it read-only.
- `url_two_first_120` and `url_two_second_120`: one turn that opens `https://example.com/a`, then `/b`. Both choosers
  name `example.com`; Tether gives the second a new id because the transcript grew.

Tether answers row 1 (this step only) and row 4 (Deny) only. The other rows change agy's standing permissions, for the
host and every subdomain. Any other variant of this screen gets no keys.
