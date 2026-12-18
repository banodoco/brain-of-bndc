## ArtCompute Micro-Grants

Free GPU time for open-source AI art.

- **First grant: 10 hours.**
- The bot approves up to **$75** on its own (≈28h L40S · 19h A100 80GB · 12h H100). Bigger asks go to a moderator.
- You get **SSH to your own Modal GPU** — paste the bot's DM into your coding agent.

Why Modal? Paying out in SOL was the bottleneck, so we moved the treasury into Modal credit. No wallet, nothing to claim, nothing to wait for.

**Your thread is your public record. Your DM with the bot is your machine.**

### How it works

**1.** Create a post in **#art-compute** describing your project and what you want to train.
**2.** Our bot reviews the application with AI and responds in your thread within minutes.
**3.** If approved, your grant is credited instantly — no address to send, nothing to claim, nothing to wait for.
**4.** DM the bot `start` to launch your machine. If your DMs are closed, post in your thread instead — the same commands work there.
**5.** The bot replies with one message: paste it into Claude Code, Codex or Cursor, or run it in a terminal.
**6.** Upload your work as you go: everything in `/workspace` survives restarts and new machines.

### Launch GPUs and rates

Your credit is real GPU time, and it works on **any** of our ten launch GPUs — mix and match per machine, stop and start as often as you like. Name the one you want when you launch: `DM start <gpu>` (e.g. `start b200`, `start rtx6000`, `start t4`).

- **T4 16GB** — $0.86/hr
- **L4 24GB** — $1.06/hr
- **A10 24GB** — $1.47/hr
- **L40S 48GB** — $2.62/hr
- **A100 40GB** — $2.82/hr
- **A100 80GB** — $3.77/hr
- **RTX Pro 6000 96GB** — $4.47/hr
- **H100 80GB** — $5.81/hr
- **H200 141GB** — $6.77/hr
- **B200 192GB** — $9.71/hr

These rates are all-in: GPU, vCPU/RAM, storage, and platform overhead are already included. Nothing is marked up on top, and unused credit stays yours. Every machine runs the same CUDA 12.8 image and mounts the same `/workspace`, so you can start small and move up as your project grows.

### Talking to your machine

In a DM — or in your thread, if your DMs are closed:

- `start` — boot a machine (defaults to your grant's GPU; or name one: `start a100`)
- `status` — uptime, GPU, remaining credits and hours, live SSH details
- `stop` — shut down now and keep the rest of your credits
- `rescue` — a free CPU-only machine to get files out of `/workspace`

You get real SSH, so anything that runs in a shell runs here: `tmux`, `nohup`, `git`, your own training loops. `rsync` and `scp` work too, and the bot's paste-ready block drops the same host, port, and key into the tool you already use.

### Low balances and rescue mode

Metering runs continuously, and the bot DMs you when **3 hours** and then **1 hour** of credit remain, so you are never cut off mid-run by surprise. When credit hits zero the machine stops and your files stay in `/workspace`.

If a machine runs out before you have downloaded your checkpoints, ask for `rescue`: a free CPU-only machine (no GPU) that mounts the same `/workspace` so you can pull everything down. Rescue gives you 30 minutes at a time, up to 90 minutes per window — no credits are spent on it. The bot also DMs you before an idle machine is stopped for you.

### Re-ups

Out of credit and making real progress? Post an update in your public grant thread — what you built, what's next, and links to the work.

Re-ups are automatic while your total stays under **$75** and under **2× your first grant**. Past that, a moderator decides — you'll be told in the thread when a decision is made.

Repeat re-ups are fine as long as the progress is real; a thread full of concrete results is what gets them approved.

### What to include in your application

- **Project description** — what are you building?
- **What the compute is for** — training, fine-tuning, inference, etc.
- **Links to prior work** — GitHub repos, demos, papers, or anything that shows your capability
- **If you already have an active grant** — include its status, scope, and progress so we can assess whether this application is distinct and fits alongside your current commitments
- You can optionally request a specific GPU type or number of hours

### Approval criteria

- Project must be **open-source** (or commit to open-sourcing results)
- **Reasonable scope** — 10–80 GPU hours should meaningfully advance the project
- **Merit and reputation** — public contributions, previous work, and clearly articulated training goals. If you're new, start small.
- **Community benefit** — the project serves the broader AI/ML community

### Grant limits

- Maximum grant: **80 GPU hours** (about $465 on an H100, $301 on an A100 80GB, or $210 on an L40S — spendable across any of them)
- The bot approves on its own up to **$75 per grant** — 28h L40S, 19h A100 80GB, or 12h H100. Larger requests are reviewed by a moderator before they start.
- First grant is capped at **10 hours**; scale up after that based on what you deliver.
- **One machine at a time.** Running two paid machines at once is not supported; stop one before starting another.
- One active grant is the default limit. Applicants with a strong, verifiable reputation and reliable delivery may be considered for multiple grants at once when each has a distinct scope and combined commitments are manageable.
- Applicants with previous grants should demonstrate concrete progress or results. If an active grant's status, scope, or progress is unclear, provide those details in the application; concurrent requests are not approved on assertion alone.

### Example projects

- **Train new control dimensions for LTX with IC-LoRAs** — you can train a whole new control dimension onto LTX in as little as eight hours
- **Train edit LoRAs for Flux, Qwen Edit, etc.** — add new modalities and control types that help models accomplish tasks they can't do out of the box

### Progress updates and delivery evidence

If you receive a grant, post progress and final results in the **same application thread**. Include concrete results, links to relevant commits, releases, demos, or papers, and a short note about what the grant helped you complete. The bot acknowledges substantive progress updates in that thread, and they count toward re-ups.

Keeping updates together lets future grant reviews consider your progress and delivery evidence alongside your application history. Linked Discord messages are fetched only from public channels that you and the bot can read; GitHub and YouTube links are kept as references and are not treated as verified results by themselves.

### Donations

Want to help fund more grants? Send SOL to our treasury:

`FBXSuVueW9Z1U2RmgmYazAX1GGdzay75AKHD9ijJpszq`

Donations are converted into Modal compute credits that pay for the machines artists run here. The wallet funds the pool — it is not a payout path, and grants themselves are never paid out in crypto.

Are you a company who wants to contribute or make a bounty? Message <@301463647895683072>

Have questions? Ask in the [Questions & Discussion](https://discord.com/channels/1076117621407223829/1479211913652207706) thread.
