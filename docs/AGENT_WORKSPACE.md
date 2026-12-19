# Billy's agent workspace

Ask: “Billy, use agents to compare six options, share the findings, and check the final report.”

The planner chooses one worker for simple work, two or three for moderate work, and up to six independent browser workers for broader requests. Plans can include up to twelve tasks, including dependent writers and reviewers. Agents share a team board and pass completed results to dependent tasks. More agents help only when work can run independently. CPU, available RAM and battery limits can reduce simultaneous workers; model calls remain separately limited so Billy can still respond.

With Watch agents enabled, browser workers have visible colored, labeled cursors and click indicators. Each browser receives its own automation input, leaving the Windows pointer alone. Windows tile on a secondary monitor when available; otherwise the left 45 percent of the primary work area remains free. Multiple jobs share the same six-worker resource budget.

Windows desktop apps do not have independent system mice or keyboards. Billy uses accessibility clicks and supported edit-field value updates where possible. Other desktop actions borrow system input, and desktop work waits when you are using the PC. Use browser versions of apps for simultaneous work. A separate Windows session or VM would be required for general desktop automation fully independent of your session.

Say “Billy, stop the email job” to cancel one job. Close an agent window to stop that worker.

Validation: scripts/team_workspace_test.py checks six-worker planning with dependent writing/review, resource throttling, and distinct window tiles. A live two-window local-page check verified that both browser cursors clicked independently while the Windows pointer stayed at the same coordinates.
