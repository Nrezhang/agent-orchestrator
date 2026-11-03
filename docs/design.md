# Design and skill choices

The brief is a terminal command center modeled on Codex CLI, with all lead and worker chats visible. The design centers on a conversation and composer. The sidebar encodes project and parent/worker relationships; skill names remain visible beside every agent. Status text accompanies color.

The skill discovery workflow comes from [find-skills](https://github.com/vercel-labs/skills/blob/main/skills/find-skills/SKILL.md): inspect the skills.sh directory, search specific needs, assess the source, then select concrete skills. The implementation provides the exact requested `npx skills add https://github.com/vercel-labs/skills --skill find-skills` bootstrap with noninteractive flags and Codex targeting.

Two discovered skills informed the build:

- [frontend-design](https://github.com/anthropics/skills/blob/main/skills/frontend-design/SKILL.md): deliberate hierarchy, restrained visual structure, keyboard focus, legible content and visual critique. Its web-oriented principles are adapted to the requested terminal interface.
- [verification-before-completion](https://github.com/obra/superpowers/blob/main/skills/verification-before-completion/SKILL.md): fresh evidence precedes completion claims; an agent's report alone is insufficient. This shapes task states, check recording and independent QA.

No third-party skill text or code is vendored here. Users install skills from their sources through the Skills CLI. Skill licensing remains with those upstream projects.

## Visual system

Terminal: native monospace type and background, cyan for conversation focus, green for agent output, yellow for attention, red for errors and magenta for skill names. ANSI palette values follow the user's terminal theme. The composer and conversation are left aligned. Structural lines mark navigation and input boundaries; there are no animated decorations.

Browser: #15191d background, #e4e8ed text, #8dd4dd focus/accent, #384149 dividers and #b3bcc8 metadata. Native system monospace preserves the terminal relationship. The conversation receives flexible width; the sidebar stays compact. On narrow screens, navigation stacks above the transcript.

## Review criteria

Check a real terminal at 120 × 36, 80 × 24 and the 66 × 16 minimum. Confirm chat switching, editing, scroll, command results, active statuses and exit/terminal restoration. Inspect wide characters and combining marks. Use the isolated demo for screenshots; never put real user conversations in public documentation.
