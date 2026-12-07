# Skills: the front door

Three procedures, written once in `skills/claude/`:

| Skill | Say this |
|---|---|
| Set up my council (onboarding interview) | "set up my council" |
| Run my council | "run my council" |
| Answer my council comments | "answer my council comments" |

Claude Code finds them through the `.claude/skills` link. Antigravity users can point `agy` at the same `SKILL.md` files. The skills call the engine (`python3 -m engine ...`); they never replace its checks.
