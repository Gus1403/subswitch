# Nov 14–18 Claude stuck replay

Run `SUBSWITCH_NETWORK_GUARD=1 PYTHONDONTWRITEBYTECODE=1 tests/replay/run.sh`.
`tests/run-all.sh` runs it on every guarded gate. The test uses synthetic
account labels, a synthetic limit transcript, a fake clock and tmux responses,
the production pane decision adapter, executor, and guarded cutover. No live
capture, account email, token, or customer text is stored here.

| Scenario | Evidence for the failure shape |
| --- | --- |
| Native wait with background shells | `wall-misses/20261116T043500Z-15.txt`; `docs/r23-stuck-episodes-20261118.md` L #31–34 |
| Usage dialog Esc, then bare prompt with shells and monitors | `wall-misses/20261118T203449Z-0.txt` after the dialog vanished; r22 usage-dialog fixture; r23 B #74–77 |
| Esc-cancelled wait | `wall-misses/20261117T142200Z-4893.txt`; r22 cancelled-wait fixture; r23 D #59–68 |
| Feedback panel above empty prompt | r22 `%5` incident and `tests/test_r22_walled_background.py` feedback shape |
| Claude binary missing, then returning | `subswitchd.log:2973,2988,2992,3004`; r23 B #74–77 |
| Target launch dies once, then retries | `subswitchd.log:2256,2303` target-launch-died on Nov 18 |
| Login-dead target becomes usable | `subswitchd.log.1:27729–27733,41127–41129`; r23 L #31–34,52–55 |
| No quota target, then one appears | `subswitchd.log.1:4108,4842`; r23 Q #6,9,15 |
| Forty stuck panes on a slow tick | `subswitchd.log.1:4108,4890`; r23 D #5,7–18 |
| Stale transcript background launches after Esc | `subswitchd.log:3017–3019,3091`; r23 B #74–77 |
| Monthly-spend dialog | `wall-misses/20261118T203449Z-5225.txt` spend wall; `tests/test_monthly_spend_wall_1108.py` modal shape |
| Safety controls: spinner, unrelated dialog, typed draft | r20–r23 screen-guard tests and Nov 18 spinner captures |

The positive invariant is dispatch within two eligible ticks once a target is
usable. A protected pane must have no move or tmux key action. The old-commit
proof uses temporary worktrees at `2939870` (native wait) and `b3e54ee`
(binary return and one failed target launch); each test fails there and passes
on r24.
