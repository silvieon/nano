# schedule daemon (`nano_schedule`, port 50071)

Jobs that run later, or again and again.

| Operation | What it does |
|---|---|
| `create(name, goal, cron \| every_minutes \| at)` | add a task, or replace the one with that name |
| `list([runs])` | tasks, their next run and how the last runs went |
| `pause(name)`, `resume(name)` | stop and continue |
| `run(name)` | run it once, now |
| `delete(name)` | delete it and its history |

In chat: "every weekday at 8, save a summary of the science news to news.md". In the
web console: the *Scheduled* page.

When a task is due, the daemon submits a plan with one `agents.run` task, so a
[sub-agent](../agents/README.md) does the job, with a sub-agent's limits: no
physical devices, no acting on websites, no new scheduled tasks, and nobody to ask.
The goal must therefore be a complete instruction. The last 30 reports are kept.

- Times are the machine's local time. In containers, set `TZ`.
- `cron` is minute, hour, day, month, weekday. `every_minutes` is at least 5.
- A task never overlaps itself: a time that comes while its last run is still
  going is skipped.
- If Nano was off at the time, the task runs once late, if that is less than
  `NANO_SCHEDULE_GRACE_H` hours ago.
- The plan id is derived from the task and its time, so a crash cannot run a job twice.
- Nano may not create a task in a turn that has read web content, so a page
  cannot plant one.

Run one replica.

| Variable | Default | |
|---|---|---|
| `NANO_SCHEDULE_RUNTIME_ADDR` | `127.0.0.1:50050` | |
| `NANO_SCHEDULE_TIMEOUT_S` | 3600 | per run |
| `NANO_SCHEDULE_GRACE_H` | 6 | how late a missed run may still start |
