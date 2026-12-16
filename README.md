# imapsieve_copy for Mailcow


## Asynchronous ham/spam learning for mailcow-dovecot

In a normal mailcow installation, spam/ham learning as a result of user actions 
is done in-line. This slows down moving mails to and from the Junk folders. This 
causes issues with timeouts on clients, which can then cause mails to be 
re-copied which results in possible infinite mail duplications, and a poor user 
experience.

The imapsieve_copy tool copies these emails to a separate directory in your 
vmail spool for later processing by the scan_reported_mails.sh script

The imapsieve_copy is inserted into the sieve processing by modifying the
normal report-spam and report-ham sieves. 

The Sieve hooks only copy. The scheduled worker uses BusyBox `flock -xn`
to exclude overlapping runs. It sends the same three requests as Mailcow's
`rspamd-pipe-*` scripts directly to the Rspamd controller socket because
the scripts exit zero even if individual requests fail.

| Report | Remove opposite fuzzy flag | Bayes | Add fuzzy flag |
| --- | --- | --- | --- |
| Spam | 13 | `/learnspam` | 11 |
| Ham | 11 | `/learnham` | 13 |

This targets Mailcow 2026-11b with Dovecot image `2.3.21.1-5` and Rspamd
image `4.2.3-2`. It uses Bash, BusyBox, Python 3 and curl in Dovecot.
The worker runs as `vmail`, which needs access to the spool and controller
socket. Keep Mailcow's `COMPOSE_PROJECT_NAME` environment variable.

This version of imapsieve_copy was developed by [Stuart Espey](mailto:stux+imapsieve_copy%20at%20mactrix.com), 
based on the original version by [Zhang Huangbin](zhb%20at%20iredmail.org),

Original version: [IRedMail Imapsieve](https://docs.iredmail.org/dovecot.imapsieve.html)


## Installation

Clone the imapsieve_copy repository into your mailcow's data/conf/dovecot 
directory, 

```
cd data/conf/dovecot 
git clone https://github.com/mrstux/imapsieve_copy.git
```

then ensure that the permissions are correct:

```
:/opt/mailcow-dockerized# ls -al data/conf/dovecot/imapsieve_copy/
total 28
drwxr-xr-x 2 root root 4096 Aug 12 13:05 .
drwxr-xr-x 6 root root 4096 Aug 12 12:31 ..
-rwxr-xr-x 1 root root  895 Aug 12 12:44 imapsieve_copy
-rw-r--r-- 1 root root 1024 Aug 12 12:58 README.md
-rw-r--r-- 1 root root  573 Aug 12 12:15 report-ham.sieve
-rw-r--r-- 1 root root  471 Aug 12 12:16 report-spam.sieve
-rwxr-xr-x 1 root root 3137 Aug 12 12:06 scan_reported_mails.sh
```

Then add the following to your docker-compose.override.yml:

```
  dovecot-mailcow:
    volumes:
      # install imapsieve_copy
      - ./data/conf/dovecot/imapsieve_copy/report-ham.sieve:/usr/lib/dovecot/sieve/report-ham.sieve
      - ./data/conf/dovecot/imapsieve_copy/report-spam.sieve:/usr/lib/dovecot/sieve/report-spam.sieve
      - ./data/conf/dovecot/imapsieve_copy/imapsieve_copy:/usr/lib/dovecot/sieve/imapsieve_copy
      - ./data/conf/dovecot/imapsieve_copy/scan_reported_mails.sh:/usr/lib/dovecot/scan_reported_mails.sh

    labels:
      # and schedule it
      - "ofelia.job-exec.dovecot_scan_reported_emails.schedule=@every 1m"
      - "ofelia.job-exec.dovecot_scan_reported_emails.command=/usr/lib/dovecot/scan_reported_mails.sh"
      - "ofelia.job-exec.dovecot_scan_reported_emails.tty=false"
      - "ofelia.job-exec.dovecot_scan_reported_emails.no-overlap=true"

```

This will mount the imapsieve_copy components over the top of the original imap 
sieve components in mailcow. 

You will need to restart dovecot and ofelia. Dovecot needs a full restart to 
re-compile the sieves. Ofelia needs a restart to install the job scheduler which 
will scan the mails.

```
docker-compose up -d && docker-compose restart ofelia-mailcow
```

## Dovecot.conf changes

No changes are actually needed, but the original author suggests adding `APPEND` 
to the `imapsieve_mailbox1_causes` property, as this should catch Outlook moves. 
[Auto learn spam/ham with Dovecot and Outlook](https://forum.iredmail.org/topic15464-auto-learn-spamham-with-dovecot-and-outlook-20132016.html)

```
 # From elsewhere to Spam folder
  imapsieve_mailbox1_name = Junk
  imapsieve_mailbox1_causes = COPY APPEND
  imapsieve_mailbox1_before = file:/usr/lib/dovecot/sieve/report-spam.sieve
 # END
```

## Testing and upgrades

Run `tests/run.sh` from a Docker host. It starts a disposable Dovecot
container without networking and uses synthetic messages, tmpfs and a
mock Unix socket. No Mailcow volumes or running services are needed.

Before an upgrade, pause scheduling, wait for active workers and copies
to finish, and privately back up the entire spool and installed scripts.
Replace both scripts together. Recreate Dovecot to refresh single-file
bind mounts and verify the mounted hashes. Before resuming scheduling,
`/usr/lib/dovecot/scan_reported_mails.sh --limit 5` inside Dovecot attempts
**real mail** across both classes, including retries. Inspect the result
before allowing an unbounded run. A failed sample counts against the limit.
Do not run the old worker on the new spool. It recursively removes work
directories, including incomplete samples.

## Queue and acknowledgements

The copier writes a private hidden file under
`/var/vmail/imapsieve_copy/{spam,ham}` and publishes a random `.eml` name
only after a successful, nonempty copy. Interrupted copies can leave hidden
`.copy.*` files for private inspection. They are never submitted.

The worker moves one file at a time on the same filesystem. Existing
`processing/{spam,ham}/*.eml` files start at fuzzy deletion. Under each
class, `bayes/` awaits Bayes and `fuzzyadd-accepted/` or
`fuzzyadd-duplicate/` awaits fuzzy addition. The worker retries outstanding
steps before new arrivals. Leave the directory structure intact.

Only the expected HTTP 200 success bodies count, including nonempty hashes
for fuzzy operations. A specific HTTP 208 already-learned reply for the
requested Bayes class satisfies that step and is counted separately on
completion. Unknown formats, timeouts and errors (including messages with
no fuzzy content) retain the sample and return a nonzero worker status.
Check retained samples privately before upgrading Rspamd or changing rules.
A second worker also exits nonzero immediately on lock contention.

Counts on stdout and syslog reflect completed controller acknowledgements.
These cannot guarantee backend persistence or exactly-once delivery. A
crash or lost reply between acceptance and a local rename or unlink can
repeat that request. Never bulk replay a backup after partial processing.

## Revision History
2021-08-12 Initial Version

2026-12-16 Fixed BusyBox locking. Spam and ham reports now stay queued until Rspamd confirms every step.
