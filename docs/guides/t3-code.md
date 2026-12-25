# T3 Code in the cloud

Give every [T3 Code](https://t3.codes) chat its own cloud computer. You pair your app once. After that, a new chat starts a computer with a fresh copy of your repository, and agents keep working when your laptop is closed.

## Set up the hub

```bash
celesto auth login
export ANTHROPIC_API_KEY=...
celesto t3 hub --env ANTHROPIC_API_KEY
```

This creates a small cloud computer, the hub, and prints a pairing link. Open the link in a browser, or add it in the T3 Code app under **Settings → Environments → Add environment**. The link pairs one device and expires after 10 minutes.

`--env` copies a variable from your terminal to the hub and to every chat, so you do not sign in for each one.

Then add a project in T3 Code from the HTTPS address of a public Git repository, and start a chat. You can also start a chat without a project to get an empty computer.

## What happens to a chat

| When | Its computer |
| --- | --- |
| You start a chat | Is created, with the branch you chose from the Git remote. Commits that you have not pushed are not on it. |
| Nothing runs for 10 minutes | Stops. You can still read, rename, pin, and archive the chat. |
| You send a message | Wakes with its files. This usually takes seconds, and sometimes a few minutes when Celesto has to move it to another host. Your message waits for it. |
| Claude asks you a question | Waits up to an hour for your answer, then stops. |
| You archive the chat | Stops, and is deleted after 24 hours. |
| You delete the chat | Is deleted with everything on it. |

Celesto deletes the disk of a computer that stays stopped for 30 days, so push work you want to keep.

## Costs

You pay for the hub all the time, and for each chat's computer while it runs. Run `celesto billing rates` to see prices. These options change what chats cost:

- `--size standard` sets the size of new chat computers.
- `--idle-minutes 5` stops them sooner.
- `--max-running 3` limits how many run at once. A new chat then stops the one that was idle for longest. If all are working, T3 Code tells you to wait.

To change them later, run `celesto t3 hub COMPUTER` with the new options. The rest stay as they are. A new `--env` value reaches a chat when its computer next wakes.

## Pair another device or update

```bash
celesto t3 hub COMPUTER
```

This prints a new link and updates the hub to your installed Celesto version. Apps reconnect after a few seconds, and running chats continue.

## Who can reach it

The hub has a public HTTPS address, and a device needs a pairing link to use it. A paired device can run commands on your chats' computers. The hub stores your Celesto API key so that it can create computers, and every chat can read the variables you pass with `--env`. Keep links private, and review devices in T3 Code under **Settings → Sharing & access**.

## Remove it

Delete your chats in T3 Code first, because each has its own computer. Then delete the hub:

```bash
celesto computer delete COMPUTER --cloud
```

Check `celesto computer list --cloud` for computers that are left.

## Current limits

- Chats run Claude only.
- Repositories must be public. To push from a chat, sign in to your Git host in its terminal.
- Searching inside chats, scheduled tasks, workflows, moving chats, and importing sessions are not available.
- The hub and its chats run a fixed T3 Code version, which changes with Celesto releases.

## Automate it

`celesto t3 hub --json` returns `data.computer_id`, `data.url`, `data.pairing_url`, and `data.expires_at`. Keep `pairing_url` out of logs.

**Implementation notes:** [`src/celesto/t3_hub/`](../../src/celesto/t3_hub/), tested by [`tests/t3_hub/`](../../tests/t3_hub/).
