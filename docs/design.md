# Design and skill choices

The terminal command center uses Textual: an equal-width Lead chat and team workspace, with a proper multiline editor, Agents/Activity/Questions tabs, scrollable cards and explicit keyboard focus. Skill identifiers and raw output stay out of the overview. Enter sends, Shift-Enter adds a line, Ctrl-L focuses the editor, and Ctrl-R expands activity details. Below 100 columns, panes stack vertically. Recorded parent relationships indent cards; status words accompany color. The engine and stored history are unchanged.

The skill discovery workflow comes from [find-skills](https://github.com/vercel-labs/skills/blob/main/skills/find-skills/SKILL.md): inspect the skills.sh directory, search specific needs, assess the source, then select concrete skills. The implementation provides the exact requested `npx skills add https://github.com/vercel-labs/skills --skill find-skills` bootstrap with noninteractive flags and Codex targeting.

Two discovered skills informed the build:

- [frontend-design](https://github.com/anthropics/skills/blob/main/skills/frontend-design/SKILL.md): deliberate hierarchy, restrained visual structure, keyboard focus, legible content and visual critique. Its web-oriented principles are adapted to the requested terminal interface.
- [verification-before-completion](https://github.com/obra/superpowers/blob/main/skills/verification-before-completion/SKILL.md): fresh evidence precedes completion claims; an agent's report alone is insufficient. This shapes task states, check recording and independent QA.

No third-party skill text or code is vendored here. Users install skills from their sources through the Skills CLI. Skill licensing remains with those upstream projects.

## Visual system

Terminal: native monospace type and background, cyan for conversation focus, green for agent output, yellow for attention, red for errors and magenta for skill names. ANSI palette values follow the user's terminal theme. The composer and conversation are left aligned. Structural lines mark navigation and input boundaries; there are no animated decorations.

Browser: a light neutral canvas, green selection, amber attention and red failures. System typography with monospace transcripts. Equal-width Lead and agent panes stack on narrow screens.

## Review criteria

Check a real terminal at 120 × 36, 80 × 24 and the 66 × 16 minimum. Confirm chat switching, editing, scroll, command results, active statuses and exit/terminal restoration. Inspect wide characters and combining marks. Use the isolated demo for screenshots; never put real user conversations in public documentation.

## Agent Desk reference

The design references Agent Desk's `bin/fleet` parent-forest and adaptive box layout, its web `graph-tree.tsx` keyboard model, `graph-cards.tsx` activity cards and `graph-layout.ts` connector relationships. Overseer's implementation is written for its own recorded chat parents and Python standard-library server, with no copied third-party code or dependency on the Claude runtime.

The browser uses a light neutral canvas, green selection, amber review/attention and red failures. Half the viewport shows the Lead conversation and half the agent workspace. Connected nested cards, keyboard selection, a full activity view and a back action work together. The terminal uses the same recorded hierarchy, stacking bordered cards with parent rails within its equal-width right pane. Text labels always accompany status colors.
