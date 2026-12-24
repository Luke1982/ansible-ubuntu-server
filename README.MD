# Ansible server setup

Automated provisioning of Ubuntu servers with roles for base configuration, web hosting, database, and mail.

## Getting started

### 1. Prepare the target server

On a fresh Ubuntu server, as root, create the `ansible` user and grant it passwordless sudo. The whole block can
be pasted at once: nothing in it asks a question.

```bash
adduser --disabled-password --gecos "" ansible
usermod -aG sudo ansible
echo "ansible ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/ansible
chmod 440 /etc/sudoers.d/ansible
```

Plain `adduser ansible` asks for a password and then for a full name, a room number and so on, and anything pasted
after it is answered into those questions instead of being run.

The user has no password: Ansible logs in with a key, and sudo asks for none. So give it the key you are logged in
with yourself, rather than `ssh-copy-id`, which would need a password to get in:

```bash
install -d -m 700 -o ansible -g ansible /home/ansible/.ssh
install -m 600 -o ansible -g ansible ~/.ssh/authorized_keys /home/ansible/.ssh/authorized_keys
```

From your own machine, check that it works before running anything else:

```bash
ssh ansible@<server-ip> sudo true
```

### 2. Install Ansible dependencies

On your local machine, from the project root:

```bash
ansible-galaxy collection install -r requirements.yml
```

### 3. Create a private inventory file

Copy `inventory-example.yml` to `private/<hostname>.yml` and fill in the server's name, IP, SSH settings and role variables. The comments in the example explain each setting.

```bash
mkdir -p private
cp inventory-example.yml private/<hostname>.yml
```

`ansible.cfg` loads every file in `private/` as one inventory, so you never pass `-i`.

### 4. Create private variable files

Create the required variable files for the roles you are deploying. Each role has a `vars/private/` directory with a README explaining the expected file structure.

| Role | Required file |
|------|---------------|
| `basic` | `roles/basic/vars/private/linuxusers.yml` |
| `mail` | `roles/mail/vars/private/mailvars.yml` |

A mail server can start with the Bayes learning of an older one. `migrate.py spam` (or `s` in the tool) sends it straight across; see [Moving a server over](#moving-a-server-over). Or put a dump of its `bayes` database at `roles/mail/files/private/bayes_dump.sql` and the first run restores it, as long as this server has learned nothing yet. See [`roles/mail/files/private/README.md`](roles/mail/files/private/README.md).

### 5. Create a playbook

Create `<hostname>.yml` in the project root. Set `hosts:` to the server's name from its inventory file, and include only the roles that apply to that server:

```yaml
---
- name: Deploy <hostname>
  become: yes
  hosts: <hostname>
  roles:
    - basic
    - web
  vars_files:
    - roles/basic/vars/private/linuxusers.yml
```

A playbook only runs on the host it names, and that name has to be in the inventory. Without it:

```
[WARNING]: Could not match supplied host pattern, ignoring: web03.majorlabel.nl
skipping: no hosts matched
```

That means there is no `private/web03.majorlabel.nl.yml` -- the playbook in the project root is not an inventory, it only names a host. See [Adding another server](#adding-another-server).

### 6. Run the playbook

```bash
ansible-playbook <hostname>.yml
```

No password prompts — Ansible authenticates via the key in `ansible_ssh_private_key_file`, and `become` uses passwordless sudo.

### 7. Bring the sites, webmail and the mail certificate up to date

A playbook run installs and configures; it never publishes a DNS record, asks
certbot for a certificate, or takes a site away. Those belong to three commands
you run on the server yourself, so you are there to read what they say. Each run
ends by naming them. After a first run, and after adding or removing a domain:

```bash
domainctl sync              # the web sites: the template block, the HTTPS redirect, file permissions
mailctl webmail sync        # webmail per mail domain, with a certificate of its own
mailctl certificate sync    # the hostname and every mail.DOMAIN in one certificate
```

`domainctl hostname` gets the certificate of the server's own name on its own, also on a server without mail.

Until `domainctl hostname` or `mailctl certificate sync` has run, a new mail server has only the empty
certificate files the playbook puts there for Dovecot to start with.

---

## Adding another server

Three files, every time:

| What | Where | From |
|------|-------|------|
| The inventory: address, SSH user, key, `hostname`, `defaultdomain` | `private/<hostname>.yml` | `cp inventory-example.yml private/<hostname>.yml` |
| The playbook: which roles that server gets | `<hostname>.yml` in the project root | copy another server's and change the name |
| The role variables, for the roles in that playbook | `roles/*/vars/private/` | the README in each of those directories |

Then check that Ansible knows it, before running anything:

```bash
ansible-inventory --list | grep <hostname>     # it is in the inventory
ansible <hostname> -m ping                     # it answers, and the key works
```

## Project structure

Each server has its own playbook (e.g. `web01.whservice.nl.yml`) in the project root, which targets that server by name. Each server also has an inventory file in `private/`, and `ansible.cfg` loads all of them as one inventory. Private variable files live under each role's `vars/private/`. None of these private files are committed to git.

## Roles

| Role | What it does |
|------|-------------|
| `basic` | Hostname, base packages, unattended-upgrades, Linux users, SSH hardening, iptables firewall (applied at boot), fail2ban, a read-only user for the NAS to copy `/home` and `/var/vmail` with (below), and the Zabbix agent when the inventory names a Zabbix server (`zabbix_server`) |
| `web` | OpenLiteSpeed with LiteSpeed's PHP 8.3, PHP-FPM and CLI from Ubuntu (8.3 on Ubuntu 24.04, 8.5 on 26.04), Composer (global), wp-cli, nvm (system-wide), Redis with the PHP extension for it (object caching), certbot, fail2ban jails for WordPress password guessing, Let's Encrypt directory, the shared virtual host template, and `domainctl` (below). With `web_nextcloud: true`, LiteSpeed's PHP 8.5 and boto3 for Nextclouds with their files at Scaleway |
| `db` | MariaDB, phpMyAdmin on a site of its own at `pma.<hostname>`, and a gzipped dump of every database every night (below) |
| `mail` | Postfix, Dovecot with full-text IMAP search (fts-xapian) and login tracking, OpenDKIM, SpamAssassin that also learns from the mail people file by hand, SOGo (webmail, calendars, address books and ActiveSync), one folder per kind of mail whatever the mail program calls it, a limit per mailbox with a warning before it is reached, 30 days in Trash and 14 more to undo a deletion, per-user, per-domain and per-website sending limits (postfwd), mail on ports 587 and 465 to a domain that doesn't exist refused for good (550) before it counts against them, a warning mail when the queue gets long or someone runs into a sending limit, no delivery reports (DSN) offered on port 25, so nobody can have this server send one in its own name, fail2ban jails for SMTP, IMAP and webmail brute force, and `mailctl` (below) |
| `office` | Collabora Online (coolwsd) behind OpenLiteSpeed at `office.<domain>`, LiteSpeed's PHP 8.5 for Nextcloud, and `officectl` (below), which sets up a Nextcloud of its own per customer at `NAME.office.<domain>`. It needs the `web` and `db` roles |
| `zabbix` | A Zabbix server (8.0 LTS, from Zabbix's own repository) with its database in MariaDB and its web interface at `zabbix.<hostname>`, served by OpenLiteSpeed, and what it watches on its own server (below). It needs the `web` and `db` roles, and runs last |

## Tuning for the machine

OpenLiteSpeed, its PHP and MariaDB are installed with settings for a small
machine: a handful of PHP processes, a 128 MB opcache with room for 10,000
files, and 128 MB of memory for the databases. A server with forty sites on it
runs out of all three at once -- the opcache fills up and throws everything away,
so every request compiles the same files again, and MariaDB reads the disk for
pages it had a moment ago.

Every playbook run writes the settings below from the size of the machine, so
they are the same after a run as before it, and a new server gets them without
anyone remembering to. They are worked out from the number of cores and the
amount of memory, which Ansible reads from the server itself.

| Setting | What it is | Where it goes |
|---------|-----------|---------------|
| `httpdWorkers` | How many workers OpenLiteSpeed runs: one per core, at most 8 (what it picks itself when the file doesn't say) | the top of `httpd_config.conf` |
| `PHP_LSAPI_CHILDREN` | How many PHP processes serve the sites: ten per core, no more than half the memory would hold with every one of them at `memory_limit`, and never fewer than four | the `lsphp` block of `httpd_config.conf` |
| `maxConns` | How many of those one OpenLiteSpeed worker may hold: 10, or less if the workers together would hold more than there are. Each worker keeps connections of its own, so workers × `maxConns` must stay under `PHP_LSAPI_CHILDREN`, or a few busy workers take every process and the requests on the others wait | the same block |
| `pcKeepAliveTimeout` | 10 seconds: a connection to PHP with nothing to do is closed after that, so its process is free again. Without it OpenLiteSpeed keeps it open forever, and the process stays busy doing nothing | the same block |
| `PHP_INI_SCAN_DIR` | The directory the settings file below is read from, after the extensions in `mods-available` | the same block |
| `LSAPI_AVOID_FORK` | Keeps the PHP processes that are there instead of stopping and starting them around every busy moment | the same block |
| `memSoftLimit`, `memHardLimit` | Off. The opcache is memory every PHP process shares, but each is counted for the whole of it, so a limit here stops processes using nothing of their own | the same block |
| `memory_limit`, `opcache.*` | The most memory one page may use, and how much compiled PHP is kept in memory for all the sites together | `/usr/local/lsws/lsphp83/etc/php/8.3/main-pool.d/99-tuning.ini` |
| `innodb_buffer_pool_size`, `innodb_log_file_size`, `tmp_table_size`, `max_heap_table_size`, `max_connections` | How much of the databases MariaDB keeps in memory, how much it may write before flushing, how big a temporary table may get before a query writes it to disk, and how many clients may be connected at once (300: MariaDB's own 151 is reached by SOGo's workers and the sites together) | `/etc/mysql/mariadb.conf.d/90-tuning.cnf` |

The two files say at the top that Ansible wrote them, so changing them on the
server lasts until the next run. The values are in
[`roles/web/defaults/main.yml`](roles/web/defaults/main.yml) and
[`roles/db/defaults/main.yml`](roles/db/defaults/main.yml), and any of them can
be set for one server in its inventory file -- `lsphp_children` and
`db_buffer_pool_mb`, for instance.

A server that was tuned by hand before may still have a file of its own in
those two directories. Ansible leaves it alone and doesn't know about it, and
PHP and MariaDB read both: delete it once, so the settings have one place they
are changed.

Of `httpd_config.conf`, only the lines in the seven rows above are Ansible's; the
rest is left the way WebAdmin wrote it. All but `httpdWorkers` go in the
`extProcessor lsphp` block, and a run stops with an error if the server's config hasn't got one,
rather than leave the settings somewhere they mean nothing.

A VPS sometimes reports the whole host's cores and memory instead of its own
share. Put the real numbers in that server's inventory file and everything above
is worked out from them:

```yaml
      server_cpus: 8
      server_memory_mb: 32089
```

PHP reads these settings when a process starts, and OpenLiteSpeed's graceful
restart leaves the processes that are already running in place. So a run that
changes them restarts OpenLiteSpeed and then stops the PHP processes that are
still going (`pkill lsphp`); the next request starts new ones. A run that
changes MariaDB's file restarts MariaDB, which is a few seconds in which the
sites have no database.

A site that needs to write somewhere still gets that directory opened up by
hand, which the playbook does not undo: `domainctl sync` sets the permissions on
the site's home, its web root and its log directory, and leaves everything
inside them alone.

## Database backups

Every night at two, a dump of every database on the server, gzipped, in `/home/dbbackups`. The ones older than 14 days go, but only after a run in which every database was dumped: failing backups shouldn't quietly eat the last good ones. A dump is written under a temporary name and renamed once it is whole, so nothing that looks like a backup is half a backup.

They are made by `dbbackups`, a user with no password at all: MariaDB knows it by its Linux name (`unix_socket`), so only that Linux user can be it, and there is nothing to read out of a file, a process list or one of the backups. It may read every database and nothing else -- `SELECT`, and what a dump needs besides: views, triggers, events and a lock on a table that isn't InnoDB.

```bash
systemctl list-timers mariadb-backup.timer     # when it last ran, and when it runs next
systemctl start mariadb-backup                 # now, rather than tonight
journalctl -u mariadb-backup -n 20             # what it did, with the size of each dump
zcat /home/dbbackups/sogo-20260930-020001.sql.gz | mariadb sogo   # putting one back
```

The hour, where they go, how long they are kept and the user's name are `db_backup_time`, `db_backup_home`, `db_backup_keep_days` and `db_backup_user` in [`roles/db/defaults/main.yml`](roles/db/defaults/main.yml). The dumps hold everything the databases hold, including the accounts in `mysql` and the password hashes in `mailserver`: they are readable by root and by `dbbackups`, and by nobody else. This server keeps them on its own disk, which is a copy, not a backup; the NAS takes them off it an hour later, with the rest of `/home` (below).

## Backups to the NAS

Our Synology NAS (Active Backup for Business) logs in over SSH every night at three and copies `/home` -- the sites, and the database dumps the hour before -- and `/var/vmail`, the mail. It logs in as `nasbackup`, and that user can do exactly one thing: read those two folders.

- It reads every file in them, including files only their owner can read.
- It sees nothing else on the server: no `/etc`, no `/root`.
- It writes, changes and deletes nothing.
- It opens no shell, so nobody can log in with its key normally.

Four pieces hold it to that, all of them written by the playbook ([`roles/basic/tasks/setup-nasbackup.yml`](roles/basic/tasks/setup-nasbackup.yml)):

1. **The user.** `nasbackup` has a home directory and a shell, and a locked password, so the key is the only way in. It is on the `AllowUsers` line of `/etc/ssh/sshd_config.d/custom.conf`; without that, sshd turns the nightly login away.
2. **The key is tied to a script.** Its line in `authorized_keys` starts with `restrict,command="/usr/local/bin/nasbackup-rsync"`. Whatever the NAS asks to run, SSH ignores and runs that script instead, handing it the NAS's own request in `SSH_ORIGINAL_COMMAND`; `restrict` turns off everything else a key can do, such as a terminal and port forwarding. The script passes on a request that starts with `rsync --server --sender` -- that is how rsync is started when someone *reads* files from this server -- and refuses and logs anything else.
3. **One sudo rule.** `/etc/sudoers.d/nasbackup` lets the user run one script as root, and only with `--server --sender` in front. Root is needed because many mail and site files can only be read by their owner.
4. **The sandbox.** That root script starts rsync in a filesystem view of its own: an empty directory with only `/usr`, `/home` and `/var/vmail` in it, all read-only, plus copies of `/etc/passwd` and `/etc/group` so owner names come through. `chroot` makes that directory the whole disk for rsync, and `setpriv` takes away every root power except reading any file (`CAP_DAC_READ_SEARCH`), so it can neither undo the read-only mounts nor get out. The view disappears when rsync stops.

The folder names in the request are deliberately *not* checked: Active Backup sends rsync's `-s`, so they aren't in the request at all -- they arrive once the copying has started. Hence the sandbox, which doesn't need to know them.

```bash
journalctl -t nasbackup-rsync                  # requests that were refused
journalctl -u ssh | grep nasbackup             # the logins themselves
systemctl list-timers mariadb-backup.timer     # the dumps are an hour earlier, at two
```

From another machine that has the private key, reading should work and `/etc` should not exist:

```bash
rsync -a -s -e "ssh -i nas_ed25519" --list-only nasbackup@web03.majorlabel.nl:/var/vmail/
rsync -a -s -e "ssh -i nas_ed25519" --list-only nasbackup@web03.majorlabel.nl:/etc/
```

### Setting it up for another server

```bash
ssh-keygen -t ed25519 -f nas_ed25519 -C nasbackup@web01.example.com   # on the server, no passphrase
```

Load the private key into the NAS, put the `.pub` line in the server's inventory file in `private/` as `nas_backup_key`, and delete the private key from the server -- it only needs the public one. Then run the playbook. Without `nas_backup_key`, none of this is installed, which is how every other server stays as it was.

Two things the playbook cannot do on a server it has already set up:

- **`AllowUsers`.** `/etc/ssh/sshd_config.d/custom.conf` is written once and never again, because who may log in is decided on the server and not in a playbook. Add `nasbackup` to the line there by hand, then `systemctl reload ssh`.
- **The NAS's own schedule**, which is set on the NAS. Keep it after the database dumps (`db_backup_time`, two o'clock) so it copies tonight's and not last night's.

## phpMyAdmin

Servers with the `db` role get phpMyAdmin at `https://pma.<hostname>`, for
example `https://pma.web01.example.com`, on a site of its own in OpenLiteSpeed.
Publish an `A` record (and an `AAAA` record) for that name pointing at the
server: nothing publishes it for you. Log in with a MariaDB user, `root` for
instance.

The site has no certificate of its own, so OpenLiteSpeed serves it with the
certificate on the HTTPS listener, which is the self-signed one OpenLiteSpeed
comes with unless you replaced it. Browsers warn about it; the warning is about
the name in the certificate, not about the encryption. Plain HTTP redirects to
HTTPS, so the database password is never sent unencrypted.

phpMyAdmin's files are in `/var/www/phpmyadmin` and the site's settings in
`/usr/local/lsws/conf/vhosts/pma.<hostname>/vhconf.conf`, where WebAdmin keeps
every site's, so WebAdmin shows this one like all the others. Every playbook run
writes that file, so change the role, not WebAdmin, for anything about this site.

The role adds the site to `httpd_config.conf` and its name to every listener for
port 80 and 443, marked with the note "Managed by Ansible: phpMyAdmin (db
role)", and leaves the listeners themselves and your other sites alone. It keeps
the previous version of that config next to it as
`httpd_config.conf.pmasite.bak`. The script that edits it, and its tests, are in
`roles/db/files/pmasite`:

```bash
python3 -m pytest roles/db/files/pmasite
```

Anyone who reaches the site can try passwords on your databases. If it doesn't
need to be open to everyone, limit it to your own addresses under the site's
Access Control in WebAdmin.

phpMyAdmin that was installed in OpenLiteSpeed's Example site is moved to this
site, out of reach of every other name that site answers to. Its settings are
kept, with a passphrase added for cookie login, so a restart doesn't sign
everybody out; the file it replaces is kept as `config.inc.php.previous`.

## Zabbix

The `zabbix` role installs a Zabbix server, and the `basic` role installs Zabbix agent 2 on every server whose inventory file names the Zabbix server that watches it:

```yaml
      zabbix_server: 127.0.0.1        # on the server that runs Zabbix itself
      zabbix_server: 203.0.113.20     # on a server another one watches
```

Both come from Zabbix's own repository for `zabbix_version` (8.0; Ubuntu's own packages stay at 7.0), and every run brings them to its newest release. The agent answers on port 10050, which the firewall opens to that address alone. The server watches itself: on the first run, the host Zabbix comes with ("Zabbix server") gets this server's name, the name its agent reports under. Another server is added in the web interface under its own hostname, with the same template. When its agent sends figures by itself (active checks, port 10051), put its address in `zabbix_monitored_servers` in the Zabbix server's inventory file, so the firewall lets it in.

The web interface is at `https://zabbix.<hostname>`, set up like phpMyAdmin: a site of its own in OpenLiteSpeed, with its own Let's Encrypt certificate as soon as its name points to the server, and a pool of LiteSpeed's PHP 8.3. Its name needs an A record (and an AAAA record). Its settings file is written by the role, so Zabbix's setup wizard never shows.

**The first login** is `Admin`. Zabbix comes with the password `zabbix`, which everyone knows, so the first run replaces it with one of its own and writes it to `/root/zabbix-admin-password`, readable by root. Log in with it, change it, and make a user of your own.

The database password is made on the server on the first run and kept in `/etc/zabbix/db-password`, readable by root; the server reads it from `/etc/zabbix/zabbix_server.d/ansible.conf` and the web interface from `/etc/zabbix/web/zabbix.conf.php`. Nothing outside the server knows it. The role forbids apt to install Apache (`/etc/apt/preferences.d/no-apache`), which would try to take ports 80 and 443 from OpenLiteSpeed.

**A new Zabbix version** (`zabbix_version`): the role keeps a copy of the database in `/var/backups/zabbix-<old version>.sql.gz` first, because the new server changes the database to its own version when it starts, and an older one can't read it after that. On the Zabbix server's own host the basic role leaves the agent alone and the zabbix role moves it along with the server; apt would otherwise take the server with the agent before the copy.

### What it watches

The role links these templates to its own host, through Zabbix's API with a token of its own (`/etc/zabbix/ansible/api-token`, made the first time with Admin's password from `/root/zabbix-admin-password`). Its own three are in [`roles/zabbix/files/zabbix-templates/`](roles/zabbix/files/zabbix-templates/); each role that runs on the server tells the agent what they ask for (its `tasks/setup-zabbix.yml`), and a template is only linked when its role does.

| Template | Problems it reports |
| --- | --- |
| Linux by Zabbix agent (Zabbix's) | CPU, memory, swap, a disk filling up, the server restarted, the agent gone |
| Systemd by Zabbix agent 2 (Zabbix's) | a running service that stopped: Postfix, Dovecot, MariaDB, OpenLiteSpeed, coolwsd, fail2ban, ... |
| MySQL by Zabbix agent 2 (Zabbix's; db role) | MariaDB down, connections refused, slow queries. It logs in as `zbx_monitor`, who sees figures and no data |
| Ansible server (basic role) | a failed systemd unit, also a timer's job (the database backup, certbot); updates waiting a week for a reboot; the NAS not logging in for 36 hours |
| Ansible web (web role) | a PHP pool with requests waiting for PHP for five minutes (every process busy, or hanging on to an idle connection); a certificate OpenLiteSpeed serves running out within 14 days, so renewing it fails |
| Ansible mail (mail role) | more mail in Postfix's queue for 15 minutes than `mail_queue_warn_at` (the number `mailctl queue check` warns from); someone running into a sending limit; the server on a spam blocklist (`mail_zabbix_blocklists`) |

The action "Report problems to Zabbix administrators" is turned on, for problems from severity Average up (`zabbix_report_severity`) and every service that stopped. Who hears about them is set per user in the web interface: under *User settings > Profile > Media*, an email address, or a phone (below).

### The app on phones

Zabbix's own app ("Zabbix", for Android and iOS, free) shows the problems and gets them as push notifications, up to 500 a day. It needs Zabbix's bridge adapter on the server, which passes them on through Zabbix's cloud service (`*.mobilebridge.zabbix.com`; it connects out only). The adapter and the app are Zabbix's own software under Zabbix's licence, not open source like Zabbix itself, so the playbook only installs it once the licence is accepted, by its version:

```bash
apt install zabbix-bridge-adapter && zabbix_bridge_adapter license show    # read it
```

```yaml
      zabbix_mobile_app_eula: "2026-09-29"    # the "EULA version" at its top
```

Then run the playbook, and add the phone under *User settings > Devices* in the web interface: the app scans the QR code it shows.

## The firewall

iptables, written by the playbook as one shell script, `/usr/local/bin/start_firewall.sh`, from [`roles/basic/templates/start_firewall.sh.j2`](roles/basic/templates/start_firewall.sh.j2). There is nothing else: no saved rule set, no `iptables-save`, no ufw. `firewall.service` runs the script at boot, and the playbook runs it again whenever it changes, so **a rule added by hand with `iptables` is gone at the next boot**. Rules belong in that template.

```bash
systemctl restart firewall     # apply the script again
iptables -L INPUT -n -v        # the rules as they are now, with what they have caught
```

Everything coming in is dropped unless a rule lets it through: HTTP and HTTPS, the OpenLiteSpeed admin panel on 7080, SSH, FTP, and the mail ports (25, 587, 465, 143, 993). POP3 is the one exception to "dropped": 110 and 995 are *refused*, with a TCP reset, as the last rule. A mail program that looks for the right settings by itself -- Outlook does -- tries POP3 first, and a dropped packet leaves it waiting for that connection to time out before it goes on, which makes setting up an account look like it has hung. A refusal answers it at once.

A role that needs a port of its own writes a small shell file into `/etc/firewall.d/`, which the script reads near the end; the mail role does that to close other mail servers' port 25 to the websites' PHP.

## Blocking password guessing

Postfix, Dovecot and SOGo each have a fail2ban jail. Banning on failed logins
alone catches two things that look identical in the log: someone guessing
passwords, and a customer's phone that still has last week's password saved and
retries it every few minutes, forever. Banning the second one permanently locks
a real customer out of their mail.

So before the SMTP or IMAP jail bans an address, it asks
`/usr/local/sbin/f2b-mail-ignore.sh` whether the address looks like a customer.
It is left alone only if all three hold: it has logged in successfully at least
twice, it is failing on no more than three accounts, and it has tried at most
one account that does not exist. A guesser fails the first test, because it
does not know any password. The other two stop an address that cracked one
mailbox from hiding behind its own successes while guessing at the rest.

This is safe because whoever already has a working password logs in first try
and never produces a failure at all, so they never reach the jail in the first
place. The jail only ever sees guessers and real customers.

Webmail is different: a failed webmail login comes from the browser's address,
which has no mail login history behind it, so the check cannot tell a guesser
from someone mistyping their own password. That jail bans for an hour instead
of forever. Calendar, contact and ActiveSync logins have no jail at all: they
leave no log line fail2ban can tell apart from a normal first request, and are
throttled by SOGo itself (`roles/mail/templates/sogo.conf.j2`).

The thresholds are in `roles/mail/defaults/main.yml`. They were fitted to one
server's traffic and checked against a month of its logs, so replay real logs
before changing them. Addresses that were let off are logged: `journalctl -t
f2b-mail-ignore`. To check the rules themselves:

```bash
bash roles/mail/tests/f2b-mail-ignore/run-tests.sh
```

### Addresses that are never banned

Localhost, and whatever is in `fail2ban_ignore_ips` in the server's inventory file in `private/`. Every jail
lets those off, so it is for addresses you own: an office where everybody shares one fixed address, say, where
one person with last week's password still saved in their mail program would otherwise get the whole building
banned. The playbook writes them to `/etc/fail2ban/jail.d/zz-ignoreip.conf`, which fail2ban reads last; `fail2ban-client get dovecot ignoreip`
shows what fail2ban is really using.

### WordPress

Web servers have two jails for WordPress, `wordpress-hard` and `wordpress-soft`, that cover every site on the
server at once. They depend on the WP fail2ban plugin on each site. The plugin doesn't write to the site's own logs:
it sends each failed login to syslog with the site's name in the tag
(`wordpress(example.nl)[1234]: Authentication failure for admin from 1.2.3.4`). PHP for every site writes to the
same journal, so one jail reads them all, and a new site needs no change to fail2ban. A site without the plugin
logs nothing, so it isn't protected: `domainctl wp check` lists those sites, and `--fix` puts the plugin on them.

The hard jail bans for a day after one attempt, for things nobody does by accident, like user enumeration or
XML-RPC multicall guessing. The soft jail bans for an hour after five wrong passwords in ten minutes, because a
customer can mistype theirs. The filters are the plugin's own (`roles/web/files/filter-wordpress-*.conf`, from
version 5.4.1). Replace them when a newer version logs new messages. To see what the jails have caught:
`fail2ban-client status wordpress-soft`.

## Managing web sites with domainctl

Web servers get `domainctl`, a command-line tool for the sites on the server. Run it as root; `domainctl --help` lists everything, and `--help` on a command explains it with an example.

| Command | What it does |
|---------|-------------|
| `domainctl add DOMAIN` | Sets a site up: its Linux user, directories, permissions, virtual host and certificate. `--webroot FOLDER` serves it from a folder of its own (below), `--no-www` leaves `www.DOMAIN` out |
| `domainctl list` | The sites with their domain, user and certificate |
| `domainctl state USER` | One word for a program to read: `served`, `made` (its user and directories are there, waiting for the domain to point here) or `absent` |
| `domainctl check [USER]` | Whether a site's names, permissions and certificate are in order |
| `domainctl delete SITE` | Removes a site, by its name or its domain; `--purge` takes the user and its files too. A site that stopped before it had a virtual host is only its user and files, so those go without `--purge` |
| `domainctl hostname` | Gives the server's own name a Let's Encrypt certificate, through a site of its own that only answers Let's Encrypt (the virtual host `Server`). Postfix and Dovecot present it |
| `domainctl sync` | Brings the template block and every site's permissions up to date. Run it by hand; the playbook only says to |
| `domainctl dns credentials` | A TransIP login: the first, another account's, or a new key for one already saved. Shared with mailctl and officectl. A domain in another TransIP account needs that account's login; each domain is published with the account it is in |
| `domainctl dns accounts` | The TransIP logins on this server, and whether TransIP accepts each |
| `domainctl dns forget LOGIN` | Removes a TransIP login and its key from this server |
| `domainctl dns list DOMAIN` | The domain's DNS records at TransIP. `--json` for a program to read |
| `domainctl dns add DOMAIN NAME TYPE CONTENT` | Adds one record; `--expire` sets its TTL in seconds |
| `domainctl dns change DOMAIN NAME TYPE CONTENT` | Changes one record, with `--new-name`, `--new-type`, `--new-content` and `--new-expire` |
| `domainctl dns remove DOMAIN NAME TYPE CONTENT` | Removes one record, after asking (`--yes` doesn't ask) |
| `domainctl wp install USER` | Installs WordPress on a site with wp-cli: its own database and MariaDB user, and the WP fail2ban plugin |
| `domainctl wp check [--fix]` | Which WordPress sites have WP fail2ban active; `--fix` installs and activates it where it isn't |
| `domainctl database add USER` | A MariaDB database and a user of the same name for a site that is not WordPress, with `--dump FILE` read into it. It says the password once and writes it nowhere: such a site keeps its settings in a file of its own, which nothing here can read. A dump inside the web root is moved out of it afterwards, since everything there can be downloaded |

`domainctl wp install` runs wp-cli as the site's user and only in an empty web root (domainctl's placeholder page
aside). The database and its MariaDB user are named after the site, and only `wp-config.php` knows the password.
The administrator's password is made up and shown once. OpenLiteSpeed may write in `wp-content/uploads` and nowhere
else, so WordPress can't update itself or install plugins from its dashboard. Do that with wp-cli as the site's
user: `su - USER -c 'wp --path=public_html/www plugin update --all'`.

### How a site is put together

Every site is one member of a single OpenLiteSpeed template, `conf/templates/webhosting.conf`, which the playbook writes from `roles/web/templates/webhosting.conf.j2` -- except a site served from a folder of its own, which has a virtual host to itself ([below](#a-site-served-from-a-folder-of-its-own)). The member's name is the site's Linux user, and the template finds everything by it: the home directory it serves (`/home/$VH_NAME/public_html/www`), the logs it writes (`/home/$VH_NAME/logs/`) and the certificate it presents (`/etc/letsencrypt/live/$VH_NAME/`). So a site's certificate is named after its user, not its domain.

The block in `httpd_config.conf` is the one named in `web_template` (`webhosting`), or one already there whose name differs from it only in case: OpenLiteSpeed's own is called `Webhosting`, and a server whose sites were set up in WebAdmin has its members in that. `domainctl` manages the block that holds the sites, rather than adding a second one beside it, and says so when a server has both. A site that was made by hand therefore shows up in `domainctl list` as it is, with its user, its home directory and its certificate; `domainctl add DOMAIN --existing-user` gives a site to a Linux user that is already there.

The user has no password. It exists to keep one site's files away from the others, not to log in with: root reaches it with `su - USER`, and sshd only lets in the users on the `AllowUsers` line of `/etc/ssh/sshd_config.d/custom.conf`. The playbook puts the users from `linuxusers.yml` with `ssh_access: true` on that line, and keeps everyone already on it: giving a site SFTP by hand, by adding its user there and giving it a password, survives the next run. To take that access away, remove the name from the line on the server, or give the user `state: absent` in `linuxusers.yml`, which takes it out as well.

OpenLiteSpeed serves and runs PHP as `nobody`, which is not in the site's group, so it is let in by ACL and no further:

- `/home/USER` and `/home/USER/public_html` — `--x`, enough to walk through, not to list
- `/home/USER/public_html/www` — `r-x`, with the same as a default entry so files uploaded later are readable too
- `/home/USER/logs` — `rwx`, since OpenLiteSpeed writes the site's logs itself

**`nobody` can read the web root but never write it**, so a CMS that uploads files, writes a cache or installs plugins fails until you open that one directory up by hand:

```bash
setfacl -m u:nobody:rwx -m d:u:nobody:rwx /home/USER/public_html/www/wp-content/uploads
```

`domainctl check` and `domainctl sync` compare the ACL entries above and put back any that went missing; entries you added yourself are left alone.

### A site served from a folder of its own

A Laravel or Symfony application keeps its pages in a folder of its own, `public`, with the rest of the
application beside it where nobody may fetch it. Every member of the template is served from the same place
inside its home directory, and OpenLiteSpeed lets a member set only its domain, its aliases and its root
directory -- never its own document root. So such a site cannot be a member:

```bash
domainctl add app.example.nl --webroot public_html/www/public
```

gives it a virtual host of its own instead, named after its Linux user, with its settings in
`conf/vhosts/USER/vhconf.conf`. WebAdmin calls this instantiating a member, and shows the site under Virtual
Hosts rather than under the template. domainctl writes the same settings the template gives every other site --
the same logs, the same `.htaccess`, the same redirect to HTTPS, Let's Encrypt's challenges from a context of
their own -- with that document root. Everything else about the site is unchanged: the same Linux user, the
same home directory, the same certificate named after the user, and `list`, `doctor`, `delete` and `sync` treat
it like any other site. The note on the virtual host says where it is served from, which is where domainctl
reads it back from.

The folder it serves is readable by `nobody` and the folders above it are only walked through, as always, so
`.env`, `vendor` and the rest of the application are not served. What the application has to write -- Laravel's
`storage` and `bootstrap/cache` -- is opened up by hand, the same way as a CMS's uploads folder above.

`--webroot public_html/www`, the usual place, puts a site back in the shared template and takes its own virtual
host away again. Leaving `--webroot` out keeps whatever the site has.

`--no-www` is for a site that has no `www` name: it isn't looked up, isn't served, and isn't put in the
certificate. A `www` already in the certificate is taken out of it, because certbot proves every name in a
certificate when it renews it, and a name this server doesn't answer for any more would fail that renewal two
months on. Take its DNS record away as well, or the next run without `--no-www` offers to serve it again.

### What `domainctl add` does

1. Works out the user name from the domain (`example.nl` becomes `example`), or takes `--user`.
2. Makes the user, its home directory, `public_html/www` and `logs`, with a placeholder page, and sets the ACL entries above. This happens whatever the DNS says, so a site that is moving here can be put in place before its domain is.
3. Looks the domain and `www.DOMAIN` up **in real DNS**, because that is what Let's Encrypt checks. The domain has to point here, and only here.
   - A name with **no record at all** is offered to TransIP, if the domain is in one of the server's TransIP accounts and uses TransIP's nameservers.
   - A name that **still points at the old server** is offered the move: it asks first, naming what it takes away, since visitors go to this server as soon as the old record expires. It never moves a name without a yes (`--yes` answers for you).
   - Either way it waits until TransIP's nameservers serve the new record.
   - When the domain still doesn't point here, that is where it stops: the directories are ready, and it says to run the same command again after the move. The virtual host and the certificate wait, because Let's Encrypt would refuse them.
4. `www` is included only when it points here. A name that doesn't resolve here would fail the whole certificate request and take the bare domain down with it, so it is left out with a warning instead. Run the command again once the record is right.
5. Adds the member to the template and restarts OpenLiteSpeed.
6. Checks that OpenLiteSpeed really answers for the domain on port 80, by fetching a file of its own from the challenge folder at each of the server's addresses. A failed Let's Encrypt validation counts against their limits; this check does not.
7. Switches the redirect to HTTPS off in the template, runs certbot as a test and then for real (`certonly --webroot`), and switches the redirect back on — always, also when certbot fails.

Run it again for the same domain whenever something stopped it: it picks up where it left off, taking over the user and directories it made itself, and adds `www` to the certificate once that record points here.

Every address record it publishes is the server's IPv4 address, for the reason in [Mail filters](#the-certificate-for-mail-programs)' neighbourhood: OpenLiteSpeed listens on IPv4 as it comes, so an `AAAA` record would cost every visitor a wait before their browser falls back to the address that answers.

Nothing is rolled back when certbot fails: the site stays up over HTTP and the message says what Let's Encrypt refused. Fix that and run `domainctl add DOMAIN` again, or take it away with `domainctl delete DOMAIN`.

### The redirect to HTTPS

The redirect lives in the shared template, between the markers `# BEGIN https-redirect` and `# END https-redirect`, so switching it off switches it off for **every** site on the server for as long as certbot runs. That is a few seconds and `domainctl` always puts it back, but it is worth knowing. The template also never redirects `/.well-known/acme-challenge/`, so `certbot renew` from its timer keeps working on its own, without anything switching anything off.

If a run is killed at exactly the wrong moment, the next `domainctl sync` switches the redirect back on and says it did.

### piSignage servers

A server with `web_pisignage: true` in its playbook gets MongoDB, Node.js, ffmpeg and ImageMagick, and can run a
piSignage server per customer, each at a name of its own:

| Command | What it does |
|---------|-------------|
| `domainctl signage add andre.milocast.nl` | A Linux user with piSignage in its home, its own MongoDB database and port (the first free one from 3000 up), run as `pisignage@USER`, with OpenLiteSpeed in front of it for HTTPS and the players' WebSockets. Run it again once the name points here to get the certificate |
| `domainctl signage list` | The piSignage servers with their domain, port, whether they run, and their certificate |
| `domainctl signage delete NAME` | Stops it and removes its virtual host and certificate; the media and database stay until it is deleted again (or `--purge`) |
| `domainctl signage restore NAME` | Reads a database from another server in, for `migrate.py signage` |

Each one has a virtual host of its own rather than a template member, because each sends its requests to another
port. The port and database are in `/etc/pisignage/USER.env`. A new one's login is pi with the password pi.

To move them from an old server, run `python3 migrate.py signage` there. It finds each piSignage server behind
Apache's `ProxyPass`, sets it up on the new server, copies its media and data folder, reads its MongoDB database in
(the old server needs `mongodump`), and points the DNS at the new server when you say yes. Run it again before
saying yes to copy what changed in the meantime.

The same move is a key on the customer's own screen in `migrate.py`: a name that Apache does nothing with but hand it
on to a piSignage server here is known for one. Its row says `signage` rather than `by hand`, its next step is "move
the piSignage server", the row of its own table is called `piSignage` and holds the port instead of saying "not
WordPress", the number that copies a website is not offered for it, and `g` moves it. The new server is asked whether it has that piSignage server already — `domainctl signage list`, not the
list of sites, since it is not one — so the row turns `done` once it is across. Its DNS is not moved before the
server is: the screens would be sent at a machine that hasn't got the thing they talk to.

### Nextclouds

A server with `web_nextcloud: true` in its playbook gets LiteSpeed's PHP 8.5 for Nextcloud and boto3, and can run a
Nextcloud per customer, each at a domain of its own, with the files people keep in it in a bucket of its own at
Scaleway:

| Command | What it does |
|---------|-------------|
| `domainctl nextcloud credentials` | The Scaleway key each Nextcloud's project, key and bucket are made with, once per server (below). Checked with Scaleway, kept in `/etc/domainctl/scaleway.json`, readable by root alone |
| `domainctl nextcloud add cloud.example.nl` | A Nextcloud with its own Linux user, database, PHP pool, virtual host, certificate, background jobs, and an empty bucket (`nextcloud-cloud-example-nl` unless `--bucket` says otherwise) in a project of its own at Scaleway, with a key that may only use that project. Says the first administrator's password once. Run it again to finish or repair one |
| `domainctl nextcloud import DOMAIN --from DIR` | Brings in an existing Nextcloud, from another server or set up by hand on this one (below) |
| `domainctl nextcloud list` | The Nextclouds with their domain, version and certificate. `--json`, also on `doctor`, for a program to read |
| `domainctl nextcloud doctor [NAME]` | DNS, certificate, permissions, settings, background jobs, the bucket, and every warning Nextcloud's own overview page has (`occ setupchecks`) |
| `domainctl nextcloud occ NAME ...` | Nextcloud's own `occ`, as the user its PHP runs as |
| `domainctl nextcloud office NAME [--off]` | Gives a Nextcloud Office in this server's Collabora, or takes it away again (below) |
| `domainctl nextcloud optimize NAME` | Puts right what a Nextcloud brought from another server, in maintenance mode: the settings of its old server (proxies, debug mode), compressed tables, 4-byte characters, small file ids, and Nextcloud's own repair steps, the slow ones too. Then domainctl's settings, and what Nextcloud's own checks still find. An import does this by itself |
| `domainctl nextcloud update [NAME]` | The next release: the newest of its major version, and from there the newest of the next one. One step per run, since Nextcloud never skips a major version |
| `domainctl nextcloud delete NAME` | Takes it off the server; `--purge` also its database, user and home. The bucket is never deleted here: do that in Scaleway's console once you are sure |

What a new one gets is what Nextcloud's administration manual recommends, and `domainctl nextcloud doctor` shows
what Nextcloud's own checks say about it:

- **PHP**: a pool of its own (`roles/web/defaults/main.yml`, `nextcloud_php_*`): 512 MB per request, 16 GB
  uploads, an hour for long jobs, `output_buffering` off, a 256 MB opcache with `save_comments` on, and APCu for the
  command line too. Its settings are in `/usr/local/lsws/lsphp85/etc/php/8.5/USER.d/60-nextcloud.ini`.
- **Caching and locking**: APCu for its local cache, Redis (database 1) for the shared cache and the file locks.
- **Background jobs**: cron every five minutes (`/etc/cron.d/nextcloud-USER`), with Nextcloud set to cron.
- **Addresses** without `index.php` (`htaccess.RewriteBase`), `overwrite.cli.url`, HTTPS, HSTS, the maintenance
  window at 1:00 UTC, phone numbers read as Dutch, and the indices a release adds put in.
- **Apps**: the ones its release brings are root's and only read; the ones from the app store go in `custom_apps`,
  which is its own. Its own web updater is off: `domainctl nextcloud update` does that.
- **Files**: in its bucket, path-style at `s3.nl-ams.scw.cloud`, with only the checksums S3 requires, and no question
  whether the bucket exists before every request. Its data directory, outside the web root, only holds its log.
- **Mail**: through this server's Postfix as `nextcloud@HOSTNAME`, when there is one; it can be changed in Nextcloud.

Its code is root's and Nextcloud may only read it, like officectl's Nextclouds: what it writes is its settings, its
app-store apps, its `.htaccess` and its temporary files. One bucket per Nextcloud, always: Nextcloud names every file
in a bucket after its number in its own database, so two in one bucket write over each other's files. `add` refuses
a bucket that already has files in it. The domain has to point here before anything is made; a name without a
record is offered to TransIP like `domainctl add` does.

#### Collabora

On a server with Collabora Online (the office role, or one set up by hand), `nextcloud_office_host` names it, like
`office.example.nl`. No Nextcloud gets to use it by itself: `domainctl nextcloud office NAME` gives one Office, and
`--off` takes it away again. With it, Nextcloud Office (`richdocuments`) is switched on and pointed at that
Collabora, with this server's own addresses as the only ones that may call back as Collabora, and Collabora's
`coolwsd.xml` gets a group for the Nextcloud's name in `storage/wopi/alias_groups`. That group is what lets it in, and
`add`, `update` and `optimize` keep the settings of a Nextcloud that has one right. domainctl only adds and removes
its own Nextclouds' groups there; the rest of the file, and a group somebody added by hand, stay as they are.
Collabora is restarted when its list changes, which closes the documents open in it, so the command asks first.
`delete` takes the Nextcloud out of it, and `doctor` says whether Office works for one that has it.

Collabora's built-in CODE server (`richdocumentscode`), a copy of Collabora that runs inside a Nextcloud's own PHP,
is never let run, with or without a Collabora on the server: every run of `add`, `import`, `update` and `optimize`
removes the app, the Nextcloud's virtual host refuses its folder, so it can't run even when somebody installs it
again from the app store, and `doctor` says when it is back.

#### Scaleway

Each Nextcloud gets a project of its own at Scaleway, named `nextcloud-DOMAIN`, with an application of the same name.
That application's policy gives it `ObjectStorageFullAccess` in that project and nowhere else, and its key, whose
preferred project is that one, makes the bucket and goes into the Nextcloud's settings. So a Nextcloud can reach its
own bucket and no other. What was made is kept in `/etc/domainctl/nextcloud/USER.json`, readable by root alone, since
Scaleway shows a key's secret once: a run that stops halfway goes on with it.

domainctl makes those with one key per server, entered with `domainctl nextcloud credentials`. Make it once in
Scaleway's console, under IAM: an application (say `domainctl`) with a policy that gives it `IAMManager` for the
whole organization, and an API key of that application, without a preferred project. That key may do anything in
the organization, so it never goes into a Nextcloud. An organization has room for 25 projects unless Scaleway is
asked for more (Organization, Quotas).

`domainctl sync` writes each Nextcloud's virtual host, PHP settings, cron file and permissions again; Nextcloud's own
settings are put back by `domainctl nextcloud add DOMAIN`.

#### Bringing in an existing Nextcloud

`domainctl nextcloud import DOMAIN --from DIR` makes a Nextcloud like `add` does out of an existing one: the same
users, files, shares and apps, on the release it had, which `update` then takes further. `DIR` is the old
Nextcloud's directory, the one with `occ` and `config/config.php`. It needs MySQL or MariaDB; one on SQLite is
moved to MySQL on the old server first (`occ db:convert-type`).

- **Its database**: with `--dump FILE` (`.sql` or `.sql.gz`) that dump is read in. Without it, the database its
  settings name is copied from this server's MariaDB, and the old one is left as it was.
- **Its files, already in an S3 bucket**: the bucket stays. Nothing is copied, and the new one gets the same bucket
  and key in its settings, so the old one must never come out of maintenance mode again.
- **Its files in its data directory**: they are copied into a new bucket at Scaleway, each under the name Nextcloud
  gives a file in a bucket, and its database is then told where they are. `--data DIR` says where the data
  directory is on this server when it isn't where the old settings say. Run the same command again if it stops: it
  copies what is still missing. Files the database knows and the disk doesn't are listed in
  `/home/USER/import-missing.txt`. Previews are made again as they are looked at. A Nextcloud with server-side
  encryption on is refused.
- **A Nextcloud on this server** is put in maintenance mode first, and stays there: the new one takes its place.
  When it served the domain itself, the domain is taken off its virtual host once the new one is ready; the rest of
  that virtual host stays. Its own Linux user usually has the name the domain would give, so name the new one with
  `--user`:

```bash
domainctl nextcloud import nc.example.nl --from /home/ncexample/public_html/www --user cloudexample
```

- **A Nextcloud on another server**: put it in maintenance mode there, and bring its directory, its data directory
  and a dump of its database here:

```bash
# on the old server
sudo -u www-data php /var/www/nextcloud/occ maintenance:mode --on
mysqldump --single-transaction nextcloud | gzip > /root/nextcloud.sql.gz
# on this one
rsync -a old.server.nl:/var/www/nextcloud/ /root/import/nextcloud/
rsync -a old.server.nl:/var/www/nextcloud/data/ /root/import/data/   # not needed when its files are in a bucket
rsync -a old.server.nl:/root/nextcloud.sql.gz /root/import/
domainctl nextcloud import cloud.example.nl --from /root/import/nextcloud --dump /root/import/nextcloud.sql.gz --data /root/import/data
```

Before it comes out of maintenance mode, the import puts right what it brought along, as `domainctl nextcloud
optimize` does: the proxies of its old server and debug mode leave its settings, tables an old MySQL stored
compressed are stored as Nextcloud wants them, its database is made to take 4-byte characters, its file ids become
big numbers, and Nextcloud's own repair steps run, the slow ones too.

When the domain still points at the old server, everything is set up and served over HTTP; point the domain here and
run `domainctl nextcloud add DOMAIN` to get the certificate. A new bucket gets a project and a key of its own,
like `add` makes.

OpenLiteSpeed's config is changed by reading it and renaming a new file into place, so two commands doing that at once would lose one another's changes. Both tools take a lock first, `/run/serverctl-openlitespeed.lock`, and hold it for the whole of the change: `domainctl add` including certbot, and `mailctl webmail sync`, `mailctl certificate sync` and `mailctl autodiscover publish` over their read and write. The second command waits; after five minutes it gives up and says another command is still busy.

### The code

`domainctl` is in `roles/web/files/domainctl`, with its tests in `roles/web/files/domainctl/tests`. The code it shares with `mailctl` and `officectl` is in `shared/serverctl`, with its own tests in `shared/tests`: OpenLiteSpeed's configuration, TransIP, DNS, certbot, Linux users, MariaDB databases and access control lists. The playbook copies that directory next to each tool, so a web server needs no mail role and the other way round.

```bash
pytest shared/tests roles/web/files/domainctl/tests
```

## Office documents and Nextcloud with officectl

A server with the `office` role runs Collabora Online: the office suite that opens a document in the browser. It
is one daemon for the whole server, at `office.<domain>`, and every Nextcloud on the server uses that one. Each
Nextcloud is a customer's own, at a name under it: `acme.office.<domain>`.

`officectl` manages both. Run it as root; `officectl --help` lists everything, and `--help` on a command
explains it with an example.

| Command | What it does |
|---------|-------------|
| `officectl endpoint` | Sets Collabora's own site up: its DNS record, its Let's Encrypt certificate, and the settings that put OpenLiteSpeed in front of it. The playbook runs this |
| `officectl add NAME` | A Nextcloud at `NAME.office.<domain>`: a Linux user, a database, a PHP pool of its own, a virtual host with a certificate, the background jobs, and Collabora switched on in it. Says the first administrator's password once |
| `officectl list` | The Nextclouds with their address, version and certificate. `--json`, also on `doctor`, for a program to read |
| `officectl doctor [NAME]` | How Collabora and each Nextcloud are doing: names, certificates, permissions, settings, the editor and the background jobs |
| `officectl occ NAME ...` | Nextcloud's own `occ` for one of them, as the user its PHP runs as. Everything after the name is handed to `occ` as it is |
| `officectl update [NAME]` | Puts the newest Nextcloud in place and brings its database up to date. All of them when no name is given |
| `officectl remove NAME` | Takes it off the server: its virtual host, certificate and jobs. `--purge` also drops its database and deletes its files |
| `officectl sync` | Writes everything officectl owns again -- Collabora's settings, the sites, the PHP settings, the jobs, the permissions -- and says whether that changed anything. The playbook runs this |

### How it fits together

Collabora itself (`coolwsd`) speaks plain HTTP on `127.0.0.1:9980` and holds no certificate. OpenLiteSpeed stands
in front of it as the site `office.<domain>`, with the certificate, and hands everything through: the pages, and
the websocket a document is edited over. That site serves one thing itself, Let's Encrypt's challenge folder.

Collabora only opens documents for the Nextclouds listed in its own settings, and officectl keeps that list: it
holds the Nextclouds on this server and nothing else, so a host added to it by hand is taken out again on the
next run. Those of domainctl stay in or out as `domainctl nextcloud office` left them. A Nextcloud neither of them
made -- an older one, set up by hand at a name of its own -- belongs
in `office_other_nextclouds` in the inventory file, or it loses Collabora on the first run.

Collabora's settings file is its own long, documented one; officectl changes the handful of values this server
needs and leaves the rest, comments and all, where the package put it. A copy of it as the package left it is
kept next to it as `coolwsd.xml.dist`.

A Nextcloud is a virtual host of its own, not a member of the web sites' template: it needs a newer PHP than the
sites share and settings of its own. So each one gets a pool of LiteSpeed's PHP 8.5 that only its own site can
reach (`roles/office/defaults/main.yml` says how much of it), with its settings in
`/usr/local/lsws/lsphp85/etc/php/8.5/ncNAME.d/`. Its Linux user is `nc` and its name; its database and MariaDB
user have that same name.

Nextcloud's own code belongs to root and it may only read it, so it cannot rewrite the program it is. The three
places it does write belong to the user PHP runs as: its settings (`public_html/www/config`), the apps it
installs itself (`public_html/www/apps`) and the files people keep in it. Those files are in
`/home/ncNAME/data`, **not** under the web root, so nothing the web server serves can reach them. Its background
jobs run every five minutes from `/etc/cron.d/nextcloud-ncNAME`.

Every Nextcloud shares the server's Redis, which the `web` role installs, for its cache and its file locking.
That is safe because the keys Nextcloud writes all start with its own instance id.

### What `officectl add NAME` does

1. Stops unless Collabora, its PHP and the certificate of `office.<domain>` are there. A Nextcloud without them
   is one nobody can open a document in, and that is better said before anything is made than after.
2. Looks `NAME.office.<domain>` up **in real DNS**, because that is what Let's Encrypt checks -- and so does
   Collabora, every time it opens a document. A name with no record at all is offered to TransIP; a name that
   points somewhere else is reported and nothing is made. The TransIP logins are the ones `domainctl dns
   credentials` saved, and the domain is published with the account it is in.
3. Makes the Linux user, the directories above, the access control entries that let OpenLiteSpeed in, and the
   settings of its PHP.
4. Makes the database and its MariaDB user, with a password only Nextcloud's own settings hold.
5. Downloads Nextcloud, checks it against the checksum published next to it, and unpacks it into the web root.
6. Sets it up with `occ`, and tells it where it is reached, that it is served over HTTPS, and what to cache
   with. Says the first administrator's name and password once: it is written nowhere else.
7. Adds its virtual host, gets its certificate the way `domainctl add` does -- checking that OpenLiteSpeed
   really answers for the name on port 80 first, then a certbot test run, then the real one -- and serves it
   over HTTPS.
8. Puts it on Collabora's list and restarts Collabora, switches Collabora's editor on inside Nextcloud, and
   tells Nextcloud where Collabora is.
9. Writes its cron file.

Run it again for the same name whenever something stopped it, or after changing a setting in this repository: it
only ever does what isn't there yet, and it is the command that puts a Nextcloud's own settings back the way
officectl keeps them.

### Updating a Nextcloud

`officectl update NAME` fetches the release the download address points at (the newest, unless
`office_nextcloud_url` says otherwise) and compares it with the one in place. When it is the same, nothing
happens. When it is newer, Nextcloud goes into maintenance mode, the release is laid out beside the old files
with this Nextcloud's own settings and the apps it installed itself in it, the two are swapped, and `occ upgrade`
brings the database up to date. It is unreachable for a minute or two.

Nextcloud's own updater is not used: it rewrites the files it runs from, and here those are root's. The old files
are left behind as `/home/ncNAME/previous-VERSION`, so a release that turns out to be wrong can be put back by
hand; the command says where they are, and they can be deleted once the new one has run for a few days.

### What the playbook does, and what it leaves alone

A playbook run installs Collabora and the PHP, writes everything officectl owns (`officectl sync`), and sets
Collabora's own site up with its DNS record and certificate (`officectl endpoint --yes`; `office_endpoint: no`
in the inventory turns that off). If the name has no record yet and TransIP can't be reached, the run says so
and carries on: everything else works without it.

It never adds, updates or removes a Nextcloud, and it never changes Nextcloud's own settings: those hold
people's files, and a playbook run is no place for them. `officectl sync` writes the files around them --
Collabora's settings, the virtual hosts, the PHP settings, the cron files, the permissions.

### The code

`officectl` is in `roles/office/files/officectl`, with its tests in `roles/office/files/officectl/tests`. It
shares `shared/serverctl` with `domainctl` and `mailctl`.

```bash
pytest shared/tests roles/office/files/officectl/tests
```

## Working on domains, mail, sites and Nextclouds from the CRM

The MajorLabel CRM is a graphical interface for part of `domainctl`, `mailctl` and `officectl`. Set `web_crm_user` in the server's
playbook to the Linux user that owns the CRM's folder, and the playbook installs `/usr/local/sbin/crm-gateway` with a
sudoers file that lets that user, and nobody else, start it as root, without arguments. Leave it empty on every other
server.

The gateway reads one question as JSON and runs one command from the fixed list at the top of its source (`ACTIONS`). It
can read and change DNS records, list the mail domains, add accounts and forwards, change passwords and sizes, change the
spam settings and sending limits of an account or a domain (not those of the whole server), publish a mail domain's DNS
records, check, set up and repair a site, list and check the Nextclouds, and give one of domainctl's Nextclouds Office or
take it away. It can't delete a site, a Nextcloud, a mail domain or stored mail.

The CRM's pages run as `nobody`, like every other site, so they don't start the gateway themselves. They leave a task in the
CRM's database, which the CRM's cron job picks up as `web_crm_user`. Never set `web_crm_user` to `nobody`: every site on
the server could then start the gateway.

## Managing mail with mailctl

Mail servers get `mailctl`, a command-line tool for the mail domains, addresses, forwards, DKIM keys, DNS records, spam settings and sending limits. Run it as root on the server; `mailctl --help` lists everything, and `--help` on a command explains it with an example.

| Command | What it does |
|---------|-------------|
| `mailctl domain add example.nl` | Adds a domain, creates its DKIM key and shows the DNS records to publish |
| `mailctl domain show example.nl` | The domain's accounts with their size and last login, and its forwards. `--json` for a program to read |
| `mailctl domain list` | All domains with their number of accounts and forwards. With `--json` everything `domain show --json` gives, for every domain at once: accounts, sizes, last logins, forwards, spam settings and sending limits |
| `mailctl address add info@example.nl` | Creates an account; asks for the password |
| `mailctl address list` | All accounts, or those of one domain, with their size and last login. `--json` for a program to read |
| `mailctl address import accounts.json` | Creates the accounts in a JSON file of addresses and passwords, for moving a server to this one |
| `mailctl import mailserver.json` | Creates the domains, accounts, forwards, spam settings, own sending limits and filters in a JSON file from another server (below) |
| `mailctl export mailserver.json` | Writes all of those from this server to a JSON file, for `mailctl import` on another one |
| `mailctl forward add sales@example.nl info@example.nl` | Forwards mail for an address |
| `mailctl status info@example.nl` | Folders, last logins, sending against the limits, recent bounces |
| `mailctl status example.nl` | Checks the domain's DNS records and whether the certificate includes `mail.example.nl` |
| `mailctl dns show example.nl` | Shows the DNS records the domain needs |
| `mailctl dns publish example.nl` | Publishes those records at TransIP; shows the changes and asks first (`--dry-run` only shows them) |
| `mailctl doctor` | Checks the server (hostname, reverse DNS, certificate, spam filter) and every domain; exit status 1 when something is wrong |
| `mailctl autodiscover publish example.nl` | Lets Thunderbird and Outlook find the domain's mail settings by themselves (below) |
| `mailctl certificate sync` | Puts the hostname and every `mail.DOMAIN` that points here in one certificate, and makes Postfix and Dovecot read it (below). Run it by hand; the playbook only says to |
| `mailctl spam set example.nl required_score 4` | Changes a spam setting for an account, a domain or the whole server |
| `mailctl limit set info@example.nl --hour 200 --day 2000` | Gives an account or a domain a sending limit of its own; `limit show` and `limit unset` go with it (below) |
| `mailctl spam learn` | Teaches SpamAssassin from everybody's Junk folder and inbox; runs every night by itself (below) |
| `mailctl queue check` | Mails `mail_queue_warn_to` who sends the mail waiting in Postfix's queue once 100 messages or more are waiting, and who ran into a sending limit in the last hour; runs every 10 minutes by itself |
| `mailctl filters show info@example.nl` | Shows an account's mail filters |
| `mailctl filters import mailserver.json` | Takes only the filters from another server's file, into webmail's list (below) |
| `mailctl filters run info@example.nl` | Runs an account's filters over the mail that is already in a folder (below) |
| `mailctl webmail brand --colour '#09526D'` | Puts webmail in the colours and the logo of whoever runs the server (below) |
| `mailctl webmail sync` | Publishes missing `webmail.DOMAIN` records at TransIP, sets up webmail with a certificate for the domains whose `webmail.DOMAIN` points here, and removes it for the others. Run it by hand; the playbook only says to |

Last logins are recorded for IMAP, which webmail and phones on ActiveSync use too; accounts that only send mail show no logins.

### How a domain's mail is set up

- Mail for `example.nl` is delivered to `mail.example.nl` (the MX record), which points to the server.
- Mail programs use `mail.example.nl` for IMAP and sending. SRV records tell them so, which lets many of them find their settings by themselves.
- The server sends mail as its hostname. The hostname must point to the server, and the server's addresses back to the hostname (reverse DNS, set at the server's provider).
- Postfix and Dovecot use the hostname's Let's Encrypt certificate for everyone, so it must include `mail.example.nl` for every domain. `mailctl certificate sync` adds the names that point to the server (below); `mailctl doctor` tells you when one is missing.

A new domain: `mailctl domain add example.nl`, then `mailctl dns publish example.nl` (or publish the records by hand when the domain isn't at TransIP), `mailctl certificate sync`, and check with `mailctl doctor example.nl`.

Every address record it publishes is the server's IPv4 address. A name is published to be reached, and an address nothing answers on costs each mail program and browser a wait before it falls back — a server whose web listeners are on IPv4, which is how OpenLiteSpeed comes, makes an `AAAA` record a delay on every first connection, and Outlook gives up on it altogether. An IPv6-only server publishes its `AAAA` record, since then that is the only way to it. SPF is a different matter and still allows both addresses: mail leaves over IPv6 from a server that has it, whatever the names point to.

`mailctl doctor` looks past the records themselves: it connects to every address these names point to, on the port that name is for, and warns about the ones where nothing answers. That is what a record left over from another server looks like, and it is invisible in DNS.

`dns publish` only touches the mail records: it replaces the MX, `mail`, DKIM and SRV records, removes a previous provider's `autoconfig` and `autodiscover` records, adds the server's addresses to an SPF record that doesn't allow the server yet (so the senders it allows keep working), and leaves an existing DMARC policy and every other record alone. A domain like `shop.example.nl` goes into the `example.nl` zone.

### The four mail folders

Every account has Drafts, Sent, Trash and Junk, and nothing else of the kind. Dovecot marks each of them with
what it is for (`special_use`, RFC 6154), and that is how a mail program finds them whatever it calls them
itself.

The programs that don't ask make a folder of their own instead: Outlook saves sent mail in "Sent Items", a
Dutch program in "Verzonden items", and there are a dozen such names. Mail put in one of those is moved on to
the folder of that kind as it arrives, flags and all, so each sort of mail stays in one folder whatever
program was used. The names are `dovecot_client_folder_names` in
[`roles/mail/defaults/main.yml`](roles/mail/defaults/main.yml), and
[`roles/mail/tasks/configure-imapsieve.yml`](roles/mail/tasks/configure-imapsieve.yml) writes a Sieve script
per kind and tells Dovecot which names they are for. Mail coming out of the standard folder itself is left
where it is: a program that moves a message from Sent to "Sent Items" would otherwise lose it. Drafts are
left alone on purpose, since a program has to find its own draft again where it saved it.

This needs Dovecot 2.4, so it is left out on a server with 2.3. There the `mailbox_alias` plugin in
`local.conf` makes the handful of names listed there open the standard folder instead; a name that isn't
listed becomes a folder of its own, as it would on any other server.

Older accounts have a folder like `.Sent Items` as a symbolic link to `.Sent`. mailctl doesn't make those any
more -- a link is a second folder to a mail program, which then copies mail between the two without end --
but it still shows one as a link in `mailctl status` and doesn't count its mail twice.

After a deploy, this checks the whole of it over a real IMAP login, on an account of its own:

```bash
mailctl address add imapsieve-test@example.nl
python3 -I tests/check-imapsieve.py imapsieve-test@example.nl PASSWORDFILE mail.example.nl
mailctl address delete imapsieve-test@example.nl --yes --delete-mail
```

[`tests/check-mail-ux.py`](tests/check-mail-ux.py) checks the rest the same way, run as root on the server
itself: the spam learning, the hidden folder for deleted mail, and the limit on a mailbox with its warnings.

When mail is moved from another server, `migratectl` maps the same names onto the four folders, so a mailbox
arrives with its sent mail in Sent instead of in a folder per program it was read with.

### The certificate for mail programs

Postfix and Dovecot present one certificate to everyone, so it has to hold every name mail programs connect to: the server's hostname and `mail.DOMAIN` of each domain. `mailctl certificate sync` keeps it that way. It asks certbot for a certificate with those names under the hostname's name, and afterwards Postfix and Dovecot read it again, without a restart. A name is only taken along once `mail.DOMAIN` points to this server; the others are named in the output, so publish their records first (`mailctl dns publish example.nl`).

Let's Encrypt checks each name over HTTP. Answering that is all an OpenLiteSpeed template of mailctl's does: the playbook installs it, its web root (`/var/www/mailcert`) holds nothing but the challenges, and each name is a member, so they show up in WebAdmin under Virtual Host Templates. A name another site in OpenLiteSpeed already answers for is left to that site, with a warning.

Once `domainctl hostname` has made the site of the server's own name, the virtual host `Server`, that site answers Let's Encrypt for the hostname and mailctl's template doesn't. Both commands keep the names the other one put in the certificate. Whichever runs first on a new server takes the empty placeholder files away, which certbot would otherwise refuse.

Run `mailctl certificate sync` on the server after adding or removing a mail domain. It only asks certbot when a name is missing or the certificate is about to expire. Certbot renews it by itself after that, and its deploy hook reloads Postfix and Dovecot, so mail programs never get an expired certificate. A playbook run doesn't do it: a certificate that is refused, or a name that no longer points here, is something to see while you are looking.

### Is spam still being filtered?

Postfix hands every message to spamass-milter, which asks spamd to score it and lets the message through untouched when spamd doesn't answer. A SpamAssassin that starts but can't do its work therefore breaks nothing anybody notices: mail keeps arriving, unmarked and unfiltered, and only the missing `X-Spam-` headers of a message already delivered show it. That is what happened on a server whose settings live in MariaDB but which had no `libdbd-mysql-perl`: every scan ended in `Error fetching user preferences via SQL`.

`mailctl doctor` now puts a test message down that same road -- the body every SpamAssassin scores 1000 by definition -- and says so when it comes back unscored, or when Postfix hands mail to no spam filter at all.

### Teaching the spam filter

SpamAssassin's Bayes half only helps when it is shown what spam and good mail look like here, and nobody has the time to do that by hand. They don't have to: every account's `Junk` folder is what people called spam themselves, and everything they keep elsewhere is what they didn't. `mailctl spam learn` hands both to `sa-learn`, which writes what it learns to the shared `bayes` database -- `bayes.cf` overrides the username, so every account teaches the same one.

A `mailctl-spam-learn.timer` runs it every night, so nothing has to be remembered. It only reads the messages that arrived or were moved since the last run, which keeps it short on a server with years of mail; `--all` reads everything again (`sa-learn` skips what it has already seen), and `--dry-run` says how much it would read. Mail nobody has opened yet is left out of the **inbox**, since it may be spam that hasn't been filed; a message filed in a folder counts whether it was read or not, because somebody put it there. That is also how a message marked as spam wrongly is put right: drag it out of `Junk` into the folder it belongs in, and the next run learns it as good mail, wherever it landed. `Trash`, `Drafts` and `EXPUNGED` teach nothing and are left out.

Each account is written down as soon as it is learned, not only at the end of the run. A run that is stopped halfway -- a timeout, a reboot -- then keeps what it did instead of starting the whole server over the next night.

A mailbox that has just been copied from another server is a special case: every message in it looks as if it arrived this minute, and the first run would hand hundreds of thousands of them to `sa-learn` for a filter the old server taught long ago. `mailctl spam skip ADDRESS` says that what is in the mailbox now needn't be learned from; mail that comes in after it still is. The migration tool does it by itself when a copy finishes.

Moving mail by hand teaches it too, without waiting for the night. A message moved into `Junk` -- or into "Spam" or another name a mail program uses for it -- is learned as spam, and one moved out of `Junk` as good mail, unless it goes to the trash, which says nothing about it. Dovecot's own Sieve scripts only drop the message in a queue (`/var/spool/spam-learn`), so moving forty messages takes a moment rather than a minute; `spam-learn-queue.timer` hands the queue to `sa-learn` every five minutes. `journalctl -u spam-learn-queue` says what it learned.

### How much mail an account may hold

Every account may hold 25 GB (`dovecot_quota_default`), and the few that need more get a limit of their own:

```bash
mailctl address quota info@example.nl          # what it holds, and what it may hold
mailctl address quota info@example.nl 90G      # more room for this one
mailctl address quota info@example.nl default  # the server's limit again
mailctl address add info@example.nl --quota 90G
```

The limit is kept in the database (`virtual_users.quota`), which Dovecot reads with the account itself, so nothing has to be restarted; mailctl tells Dovecot to forget what it cached. `mailctl status ADDRESS` shows how full the mailbox is, mail programs and webmail show it too, and `mailctl doctor` warns about every mailbox over 85%. The account itself gets a mail at 85% and at 95%, in Dutch and English, from `mail_quota_warn_from`.

A full mailbox refuses new mail with "552 Mailbox full", which the sender hears about at once; the message that crosses the limit is still let in, so nothing is lost on the way. `mailctl export` and `mailctl import` carry the limits, so moving a server keeps them.

### How many recipients an account may send to

An account may send to 30 recipients an hour and 300 a day (`mail_send_limits`), and all accounts of a domain together to 100 and 1000 (`mail_domain_send_limits`). An account or a domain that needs more gets its own:

```bash
mailctl limit show                                          # the normal limits, and everyone with their own
mailctl limit set news@example.nl --hour 500 --day 2000
mailctl limit set example.nl --hour 300 --day 3000          # all its accounts together
mailctl limit unset news@example.nl                         # the normal limit again
```

An account with its own limit no longer counts towards its domain's, so for a newsletter it is enough to raise the limit of the account that sends it. A domain's limit leaves that of each account as it is.

mailctl keeps these in `/etc/mailctl/send-limits.json` and writes them as rules to `/etc/postfix/postfwd-own.cf`. postfwd reads `postfwd-first.cf` (`mail_postfwd_rules_first`), then that file, and then `postfwd.cf` with the limits of the playbook, so what is set with mailctl also goes before `mail_send_limits_by_account`. A change counts at once and nobody's count starts again. A playbook run keeps them (`mailctl limit sync`), and so do `mailctl export` and `mailctl import`.

### How big a message may be

40 MB, sent and received alike: Postfix has one limit for both (`mail_message_size_mb` in [`roles/mail/defaults/main.yml`](roles/mail/defaults/main.yml)). It counts the whole message, and a file is about a third bigger once it is encoded to travel, so the biggest attachment that really goes through is roughly 30 MB.

```bash
postconf message_size_limit                    # what it is now, in bytes
```

Postfix's own default is 10 MB, which is below what people send each other now: it was turning away mail from Microsoft and Google senders. The big providers accept 25 MB themselves, so a message above that may still be refused by whoever receives it -- but that is their decision, and this server no longer makes it for them.

A message that arrives from another server too big is refused on the spot with "552 Message size exceeds fixed limit", so the sender hears about it at once. A message *sent* from here is different: webmail and ActiveSync hand it to Postfix without saying how big it is first, so Postfix takes it in and stops partway, with `warning: <id>: queue file size limit exceeded` in the mail log. The mail program is only told that it failed -- Outlook says "one or more attachments are too large" -- so that warning line is the thing to grep for when somebody cannot send. Nothing else gets in the way first: webmail accepts far larger uploads, and how much an account may *hold* is the quota above.

### Deleted mail, and emptying Trash and Junk

Mail in `Trash` and `Junk` goes after 30 days, counted from when it was put there (`dovecot_trash_days`). Everything that is expunged -- by emptying the trash, by deleting for good, or by that clearing out -- waits 14 more days in a hidden folder called `EXPUNGED` (`dovecot_expunged_days`) before it is really gone. Mail programs and webmail don't show that folder, it doesn't count towards the quota, and a message that was only moved isn't kept there twice. To put something back:

```bash
doveadm move -u info@example.nl INBOX mailbox EXPUNGED SINCE 2026-11-01
doveadm move -u info@example.nl INBOX mailbox EXPUNGED HEADER Subject "the invoice"
```

Tell a customer who keeps mail in `Trash` before the first clearing out: after a migration everything there counts from the day it was copied.

### Webmail

Webmail, calendar and contact sync, and ActiveSync are at `https://webmail.DOMAIN` for every mail domain whose `webmail.DOMAIN` A and AAAA records all point to the server. `mailctl webmail sync` does all of it:

- A domain at TransIP without any `webmail.DOMAIN` record gets one, pointing to the server; a record that's there is left alone. It waits (up to 5 minutes) until TransIP's nameservers serve the new record. This needs the TransIP login (`mailctl dns credentials`); `--no-dns` skips it.
- Each domain whose `webmail.DOMAIN` points to the server gets a site: a virtual host in OpenLiteSpeed, its settings in `conf/vhosts/webmail.DOMAIN/vhconf.conf`, with a Let's Encrypt certificate of its own that certbot gets through the site.
- Sites whose record no longer points here, or whose domain is gone, are removed with their certificates.

Run it yourself, on the server, after adding a domain or changing a `webmail.DOMAIN` record. A playbook run never does: it publishes DNS records, asks certbot for certificates, and takes sites away again, which is not something to discover afterwards. A run says so and names the command. `mail.DOMAIN` stays the name for IMAP and sending.

`mailctl domain add`, `dns show` and `dns publish` include the `webmail.DOMAIN` records and the `_caldavs._tcp` and `_carddavs._tcp` SRV records, which point calendar and contact apps at `https://webmail.DOMAIN` by themselves. `mailctl doctor` shows how a domain's webmail is doing, and `mailctl domain delete` takes its site and certificate along.

Webmail carries the colours and the logo of whoever runs the server. `mailctl webmail brand --colour '#09526D' --logo logo.png --bar-logo logo-white.png --icon icon.ico` puts them in place; without arguments it says what is set, and `--clear` puts SOGo's own back. The sites serve these files by the names SOGo's pages ask for, so an upgrade of SOGo doesn't undo them, and the colour is SOGo's own stylesheet with its palette recoloured: the colour given takes the place of SOGo's green-teal exactly, and every shade of it moves along, keeping how far it stood from white. Colours that say something -- the red of a warning, the green of the save button -- keep their own hue. The files the playbook installs are in [`roles/mail/files/webmail-branding`](roles/mail/files/webmail-branding); `mailctl webmail sync` makes the stylesheet again whenever SOGo's own is newer, which it is after an upgrade.

Calendars, address books and SOGo's settings live in the MariaDB database `sogo`: back it up along with the mail.

Outlook and the phones on ActiveSync ask two things of the server. One worker each while they wait for changes, for up to 280 seconds: `sogo_workers` has to be about the number of devices plus five, or webmail waits behind them. And the first sync of a mailbox in batches (`SOGoMaximumSyncWindowSize`, `SOGoMaximumSyncResponseSize` in `sogo.conf`): in one answer a full mailbox takes minutes to build, Outlook hangs up before it is done, and the folders arrive while the mail in them never does.

### Mail filters

An account's filters are Sieve scripts, and Dovecot runs **one** of them: the active one. Webmail (SOGo) is where filters are edited: it keeps them in its own database, renders them into the script named `sogo` and makes that one active, so a filter kept in any other script stops running the moment someone saves filters in webmail.

That is why filters that come in with `mailctl import` are put in webmail's list, and run from webmail's own script straight away. A rule webmail's editor can't express -- a test on a header it doesn't offer, a test on whether a header is there at all -- is named with the reason and left in a script of its own, which doesn't run while webmail's filters do. `mailctl filters show ADDRESS` shows every script an account has and marks the active one. `mailctl filters import mailserver.json` takes the filters, and nothing else, out of the file [`mailctl export`](#moving-a-whole-mail-server) writes on the other server: for accounts that are already here, or whose mail came over by other means. It puts their rules in webmail's list the same way, writes webmail's own script so they run at once, and leaves a filter an account already has under that name alone unless `--replace`. Add an address to take one account's filters only, and `--dry-run` to see what it would do. Webmail names the flags its editor offers `seen` and `flagged`, and refuses to save **anything** in its editor while one filter holds a flag under its Sieve name (*Sieve generation failure: Action with invalid flag argument*); `mailctl filters repair` gives them the names webmail wants, for one account or for all of them. Filters only sort mail as it arrives, so mail that came in before them stays where it is; `mailctl filters run ADDRESS` runs the account's active filter over a folder that is already there (the inbox unless `--folder` says otherwise) with Dovecot's own `sieve-filter`, and `--dry-run` says what it would move before anything is touched. After the account's own filter, the server's own runs for everyone: it files what SpamAssassin marked in `Junk`.

A rule left behind leaves the account in a state worth knowing about: webmail's Filters screen then says *An external Sieve script is active* and offers to handle everything in one click, which switches that script off and puts webmail's own filters -- which hold none of those rules -- in its place, so they stop sorting mail and the filter list shows empty. `mailctl filters import` and `mailctl filters show` both warn about it and name the script; the script itself stays where it is, so `doveadm sieve activate -u ADDRESS NAME` puts it back. What used to be left behind and now comes over: a rule the editor it came from had switched off (`if false # <the rule's own test>`, as Roundcube writes one) is a filter in webmail's list that is switched off there too, an away message written to come from the account itself is webmail's own away message, and an away period written on the message's own `Date` header becomes webmail's period, which is on today's date.

### Autoconfig and autodiscover

`mailctl autodiscover publish example.nl` sets up a site at `autodiscover.example.nl`, with `autoconfig.example.nl` as alias, which gives Thunderbird (autoconfig) and Outlook (autodiscover) the settings for `mail.example.nl`, and publishes both names at TransIP. A phone asking the same site for ActiveSync is sent to `https://webmail.example.nl/Microsoft-Server-ActiveSync`, which is where SOGo serves it: `mail.example.nl` has no web site at all, so a phone left to guess it is answered with a 404. The site is a member of an OpenLiteSpeed virtual host template the playbook installs, so it shows up in WebAdmin under Virtual Host Templates; mailctl adds the templates to `httpd_config.conf` the first time. Outlook asks over plain HTTP first, with an empty request, and is sent on to the HTTPS address, where it posts the email address: answered straight away it would get the settings without a login name, try the part before the `@`, fail, and be banned for guessing.

Apple is the exception: Apple Mail asks neither autoconfig nor autodiscover for an IMAP account. The site has a page for it at `https://autoconfig.example.nl/apple`, where somebody fills in their address and gets a configuration profile for iPhone, iPad or Mac: IMAP and SMTP at `mail.example.nl` over SSL, with the device asking for the password while it installs. Only addresses of that domain are accepted, and the page never says whether an address exists. It is on HTTPS only, and iOS calls the profile "not verified" because nothing signs it. An Apple device set up as an **Exchange** account instead needs no profile at all: it finds everything through autodiscover, and gets push mail, calendars and contacts from SOGo.

The site goes on HTTP first, since that is where Let's Encrypt checks a name and no mail program should meet another site's certificate in the meantime. The command then waits until both names point to this server — up to two minutes, for the records it has just published — asks certbot for the certificate itself, and switches the site to HTTPS.

When a name doesn't point here yet, or Let's Encrypt refuses, it says which and leaves the site on HTTP, with the command for the step it couldn't take:

```bash
certbot certonly --webroot -w /var/www/mailautodiscover --cert-name autodiscover.example.nl -d autodiscover.example.nl -d autoconfig.example.nl
mailctl autodiscover publish example.nl   # again: switches HTTPS on
```

Before certbot is asked, mailctl checks that OpenLiteSpeed really answers for the names on port 80, since a refused validation counts against Let's Encrypt's limits. An address where nothing answers at all is reported, not an error: Let's Encrypt falls back to the other address family, which is what happens on a server whose listeners are on IPv4 while the names also have AAAA records. An address where *another* site answers does stop it, because Let's Encrypt takes that answer and fails the validation.

Every certificate mailctl asks for has an RSA key, though certbot makes an elliptic-curve one by default: these are served to mail programs and to Microsoft's own ActiveSync servers, which phones using Outlook go through, and those refuse a certificate they see no RSA cipher suite for. Certbot renews the certificate by itself, and its deploy hook restarts OpenLiteSpeed so it uses the new one. `mailctl doctor` shows how a domain's site is doing, and `mailctl domain delete` takes the site along. `dns publish` keeps the two records of a domain that has the site, and removes a previous provider's for the other domains.

The first time, `dns publish` asks for the TransIP login and a key pair's private key (`mailctl dns credentials` enters another account's, or a new key for one already saved). Make the key pair in TransIP's control panel, under the API settings of the account, and put the server's addresses on its whitelist; mailctl shows them. It checks that TransIP accepts the key and saves both in `/etc/transip`, readable only by root: the first login in `transip.json` and `transip.key`, those of other accounts in `accounts/LOGIN.json` and `accounts/LOGIN.key`. domainctl and officectl use the same logins, and each domain is published with the account it is in; `domainctl dns accounts` lists them. A login mailctl kept in `/etc/mailctl` before is moved there by the playbook, as another account's when `/etc/transip` already has a different one. Try it without changing anything: `mailctl dns publish example.nl --dry-run`.

Every command asks for what you leave out. In scripts, pass everything on the command line and give passwords through standard input, never as an argument:

```bash
mailctl address add info@example.nl --password-stdin < password.txt
mailctl address delete info@example.nl --yes --keep-mail
```

Moving a server brings tens of accounts whose passwords are already known. `mailctl address import accounts.json` creates them from a file of addresses with their passwords, or of entries with an `address` and a `password`:

```json
{"info@example.nl": "a password", "sales@example.nl": "another one"}
```

The file is read and checked whole first, so a mistake in it is found before any account exists; an address that is already there is left as it is, and every domain has to be on this server already. `--dry-run` checks the file and creates nothing. Delete the file afterwards: it holds the passwords in plain text, and mailctl says so when others can read it.

### Moving a whole mail server

Dovecot indexes mail for IMAP search as it arrives, and a playbook run queues everything already there. Mail copied onto the server after that is indexed on the first search in a folder, unless you queue it yourself: `doveadm index -A -q '*'`.

The mail role runs on Ubuntu 24.04 (Dovecot 2.3) and 26.04 (Dovecot 2.4). A mail server can't be upgraded from one release to the other in place: the upgrade keeps the Dovecot configuration this role writes and Dovecot 2.4 refuses it. Set up a new server and move the mail across.

`mailctl import mailserver.json` brings over a whole mail server at once: its domains, its accounts with their passwords, its forwards (and who may send as the forwarded address), its spam settings and every account's Sieve filters. Write the file on the old server with `mailctl export mailserver.json`, or, on a server without mailctl, with [`roles/mail/files/export-mailserver.sh`](roles/mail/files/export-mailserver.sh): copy it there and run `sudo ./export-mailserver.sh mailserver.json`. It reads the same tables this role sets up, needs `jq`, and changes nothing. `--domain example.nl` writes one domain instead of the whole server: its accounts, its forwards, the spam settings of the domain and its accounts, and their filters, without the settings of the server itself.

Importing the same file again creates nothing twice: a domain, account or forward that is already here is named and skipped, a spam setting for the whole server is only added where this server has none, and filters are only put in for the accounts the import creates. So a run that stopped halfway can simply be run again, and the file can be imported on a server that already holds part of it.

```json
{
  "version": 1,
  "domains": ["example.nl"],
  "addresses": [{"address": "info@example.nl", "password_hash": "{SHA512-CRYPT}$6$..."},
                {"address": "sales@example.nl", "password": "a password"}],
  "forwards": [{"source": "sales@example.nl", "destination": "info@example.nl", "send_as": true}],
  "spam": [{"target": "server", "setting": "required_score", "value": "5"},
           {"target": "example.nl", "setting": "welcomelist_from", "value": "*@partner.nl"}],
  "sieve": [{"address": "info@example.nl", "name": "roundcube", "active": true, "content": "require ..."}]
}
```

Every part may be left out. Accounts keep the password hash the old server has, so nobody needs a new password; a password in plain text works too. Hashes are kept as they are, with their scheme in front so webmail reads them too. For every account whose hash isn't SHA512-CRYPT, like this server's, the import asks for a new password in a terminal, and Enter keeps the hash; `--keep-hashes` doesn't ask. Weak hashes, like MD5-CRYPT, are pointed out. An account whose hash Dovecot here can't read needs a new password, or is skipped. What's already on this server is summed up in one line; `--verbose` names it. The whole file, and every filter's syntax, is checked before anything is created. Domains and accounts that are already on this server are left as they are, and so are their spam settings and filters; a spam setting for the whole server is only added where this server has none. Running the import again carries on where it stopped. `--dry-run` only checks the file. New domains get a DKIM key; publish their DNS records afterwards (`mailctl dns show` or `mailctl dns publish`). The file holds password hashes, so the export makes it readable by root only; delete it once it's imported.

The code is in `roles/mail/files/mailctl`. Its tests start a throwaway MariaDB or MySQL server and run against the library versions of both Ubuntu releases:

```bash
cd roles/mail/files/mailctl
python3 -m venv /tmp/mailctl-24.04
/tmp/mailctl-24.04/bin/pip install -r tests/requirements-24.04.txt
MAILCTL_REQUIRE_DB=1 /tmp/mailctl-24.04/bin/pytest tests
```

Do the same with `tests/requirements-26.04.txt` (ideally on Python 3.14) for Ubuntu 26.04. The tests use the database server installed on your machine. To use another one, like MariaDB from Ubuntu's `mariadb-server-core` and `mariadb-client-core` packages (download both with `apt download` and unpack them into one folder with `dpkg -x`), point `MAILCTL_TEST_DB_PREFIX` at that folder. Without `MAILCTL_REQUIRE_DB=1` the database tests are skipped when there's no server; with it they fail. Database servers refuse to run as root, so run the tests as a normal user.

## Moving a server over

For moving a hand-built server onto one built with this repository. Run it from the old server, as root; the new server only has to be built.

1. Copy [`shared/migrate/migrate.py`](shared/migrate/migrate.py) and [`migratectl.py`](shared/migrate/migratectl.py) beside it to the old server: `scp shared/migrate/migrate.py shared/migrate/migratectl.py root@<old-server>:`. When the new server's migratectl is older than that one, or another file of the same release, migrate.py puts its own there when it connects, so the new server's half is never copied by hand.
2. On the old server, as root: `python3 migrate.py key`. It prints a key. Paste that line into `/home/ansible/.ssh/authorized_keys` on the new server (once).
3. On the old server, as root: `python3 migrate.py`. That is the tool. It asks for the new server's name the first time and writes it down, looks around, and shows **one row for each customer**: where its mail, its website and its cron jobs stand (`to do`, `part`, `done` or `-`) and, at the end of the row, the next step for it in plain words. A customer with nothing left to move is not called finished while the world still comes here for it: the look around asks the public resolver, once per name, where each customer's website and mail are sent now, and the last column says `point the mail's DNS`, `point the website's DNS` or `stop keeping the mail here` instead. That customer is counted with the ones still to go.
4. It then stays up and asks what to do. A number does that customer's next step and nothing more; `a` does the next step of every customer in turn; `3 all` does every step customer 3 has left; `i 3` says in sentences what customer 3 holds and why a part is not moved; `p 3` gives customer 3's mail accounts new passwords; **`t` prints what is still to do over every customer** — mail that is not all there, messages that are still only here, redirects that are not set up, mail this server still delivers itself although the world sends it on, and names that still point here, each with its customer's number in front of it; `s` moves the spam learning; `r` looks around again, `q` or Ctrl-D leaves. On a customer's own screen, `c` counts the messages of each of its mailboxes on both servers with imapsync itself, folder by folder, `f` copies a site that is not WordPress, `g` moves its piSignage server when it has one, `n` moves its Nextcloud when it has one (its directory and its database; its files stay in the S3 bucket they are in, and the one here goes into maintenance mode for good, since two Nextclouds writing in one bucket write over each other's files), and `k` brings its webmail address books and calendars over. The table's own "next step" is about what can be **moved**, so a customer it calls "nothing to move" may still be in that list. After each step it prints the report of it and draws the screen again, so what is on it is what the new server really has.
5. Each report says what moved, the DNS records for it, and what you still have to do by hand.

Everything the tool never moves — names with nothing to move, sites that are not WordPress, the server's own cron jobs, its webmail names, databases that belong to no site — is counted in one sentence under the table, never as a row of its own. `migrate.py list` shows all of those, item by item.

The commands do one thing each and stop, which is what a script wants: `migrate.py list --host <new-server>` shows every item there is and changes nothing; `migrate.py move 1-3 --host <new-server>` does the next step of those customers, and `migrate.py move all` the next step of every customer, exactly as `a` does at the prompt; `migrate.py check --host <new-server>` says which server answered and whether `mailctl` and `domainctl` are there; `migrate.py report` prints the report for what has been done so far, from its notes, and `migrate.py report --all` adds the lists about the whole server (sites that are not WordPress, databases and cron jobs that belong to no site, what could not be read), which `list` also shows. `migrate.py forget` forgets the new server's name, so it is asked for again; `--host` on any command replaces it. `--no-colour` leaves the colour off, as `NO_COLOR` and a pipe do.

The old server's own webmail, autodiscover and autoconfig addresses are not listed as sites: the new server has its own. Cron jobs that belong to no site, like the system's own, are counted in one line.

It moves:

- Mail domains, with their accounts and passwords, forwards, filters, and the spam settings of the domain and of each account. What `mailctl` warned about over there while it made them is printed here as it wrote it, each line once: a rule [webmail's own filters](#mail-filters) have no place for is named nowhere else, since the domain itself was made and is reported as done.
- WordPress sites, with their files and database.
- Domains that are nothing but a redirect, whole and without copying a byte. Their `Redirect`, `RedirectMatch` and `RewriteRule` lines are read from Apache, nginx and OpenLiteSpeed, written as Apache rules, and put in the new site's own `.htaccess`: every site on the new server is an instance of one shared OpenLiteSpeed template, which no site may change, and that template loads each site's `.htaccess` (`autoLoadHtaccess`). What a name does besides redirecting — a `ProxyPass`, a rewrite inside the site, an nginx rule with variables that have no Apache equivalent — is never guessed at: it is named on the customer's screen and in the report, to set up by hand.
- Sites that are not WordPress, with `f` on the customer's screen. It offers the databases on this server, the ones that belong to no site first; `s` at that question leaves that site alone and goes on to the next one, since the question is the first thing `f` asks and a customer may have a site you didn't come for. It dumps the one you pick into the site's own directory with `mysqldump --single-transaction --quick`; the files and the dump go over in one rsync, and the new server makes the database and reads it in (`domainctl database add`). What it cannot do is write the new password into the site: such a site keeps its database settings in a file of its own, and nothing here can read which. So the new server says the password once and the screen shows it with the database, the user and the host, to put in place by hand. The dump is then moved out of the web root there, where anyone could have downloaded it. Until that is done the customer's row says `copy it`, and its next step is "copy its files".
- The cron jobs that belong to a site, with their paths and their PHP rewritten for the new server. A job that uses something outside the site is shown and skipped.
- A Nextcloud whose files are in an S3 bucket, with `n` on the customer's screen. A web root with `occ` and `config/config.php` in it is one; its row says `nextcloud`. After a yes it goes into maintenance mode here and **stays in it**: the new one gets the same bucket and key, and two Nextclouds writing in one bucket write over each other's files. Its directory (without a data directory inside it) and a dump of its database go to `/var/lib/migrate/nextcloud/USER` on the new server, which runs `domainctl nextcloud import ... --no-dns` with them. Then it asks whether to move the DNS, which `domainctl nextcloud add DOMAIN --yes` does there, with the certificate; number 6 does the same later. Its own cron job stays here: domainctl gives the new one its own. One with its files in its data directory, or its database on another machine, is not moved: see [Bringing in an existing Nextcloud](#bringing-in-an-existing-nextcloud).
- What SpamAssassin has learned about spam (its `bayes` database), with `s` at the prompt or `migrate.py spam`. It is added to what the new server learned itself, after asking when that is anything at all: per token the counts of both are added up, and a message both have already learned from is not counted twice. It goes into a database beside the new server's own first, and is merged into it in one transaction once all of it is there.
- The address books and calendars of webmail, with `k` on a customer's own screen. SOGo keeps them in a database of its own and not in the mailbox, so the messages being across does not bring them: the customer would open webmail on the new server to an empty address book. `sogo-tool backup` writes each account's out here, the files go over with rsync, and `sogo-tool restore` reads them back in there — the account's settings first, which hold its signature and its filters, then every folder. That is SOGo's own way of doing it and survives the two servers running different versions of it, where copying its tables across by hand would break the first time a newer SOGo kept them differently. A folder that is already there is added to and never emptied, so doing it twice costs time and nothing else, and a server that never ran webmail simply has nothing of it to copy.
- The messages in the mailboxes, with `9` on a customer's own screen. imapsync runs on the new server and reads the mailbox here over IMAP, one account at a time, and asks for that account's own password; nothing here is deleted and no message is copied twice, so a copy that was stopped and started again brings over what is new since. A copy of tens of gigabytes keeps running on the new server when the tool is closed. The customer's screen holds how much the mailboxes hold here beside how much of it the new server has, so you can see which mail is across already. What settles it is imapsync's own word: after each copy it says how many messages it found here that the new server hasn't got, and the screen reads that, not the files. A maildir holds files dovecot doesn't serve as messages, so the two servers never add up to the same number, and counting them was inventing messages that were never missing. Where imapsync has never run the files are still counted, by message and not by size. Mail that landed here after the last copy counts as still to come: both servers say how long ago, never when, so a clock that differs can't hide it. Those numbers are read off the maildirs here and there, which is quick and needs no password; `c` on the customer's screen asks imapsync itself instead (`--justfoldersizes`), which opens both mailboxes with the account's own password and counts every folder on each side, so you see exactly which folder is short. It copies nothing. A mailbox that was moved between servers before carries more than one name for the same folder: its sent mail opens as `Sent` and as `Verzonden items` and as `INBOX.Sent`, all three the one folder here. imapsync's `--automap` knows `Sent` and `Drafts` and `Trash` and `Junk` by those names but not with `INBOX.` in front of them, so a `--regextrans2` beside it says that those belong in the folder of that name on the new server; without it the copy makes a second folder there and the mailbox keeps its sent mail twice, in two folders, for ever. Only those names lose the prefix: another folder under `INBOX` is the only copy of that mail there is, and taking it out from under `INBOX` would put it where the customer doesn't look. `c` folds those names back together as well, and counts a folder that answers to three names once: counting it three times said three times as much was missing as really was. What a mailbox **weighs** is never compared between the two servers: the new one may keep its mail compressed where the old one keeps it plain, and one account here serves 10.6 GB of messages out of 5.4 GB of files. Judged on its bytes a mailbox that was wholly copied read "part" for ever, while the board above it called the mail done and offered to point its DNS. The board's own **Messages** column says how many messages are still only here, which is what those minutes of measuring at the start of a run are for; the measurement is written down and the next run reads it back.

`p 3` at the prompt gives every mail account of customer 3 a new password: one strong password per account, made on the old server and set with `mailctl address password --password-stdin` on the new one, so it is never an argument of a command and never in the notes. The addresses and their new passwords are printed once and go into the report of that run, under a heading saying they are written down nowhere else. It is never automatic: an account whose password the customer already knows keeps working until somebody asks for this.

It does not move:

- Sites that are not WordPress and are not a redirect either.
- DNS. The report prints the records each mail domain needs, and the addresses a site's A and AAAA records must point at.
- The server's own spam settings. The new server keeps its own; the report lists the old server's.

The report ends with what is still yours to do by hand: catch-all addresses and send-as permissions that could not move, sites that are not WordPress, databases and cron jobs that belong to no site, and anything the tool could not read.

`--domain example.nl` (for `list` and `move`) looks at one mail domain and its sites only. `--user name`, with `--domain`, gives that site another Linux user on the new server: two domains of one company, like `example.nl` and `example.com`, would otherwise come down to the same user, and the second is shown and not offered. `migrate.py again example.nl` is for a site that has already moved: it copies the files once more and replaces the new server's database, after asking.

Starting up stays cheap on a server with a lot on it: the mail database, Apache's virtual hosts, the crontabs and the database sizes here, and on the new server only the two lists it reads once (`mailctl domain list` and `domainctl list`), which is enough for every row. What a cron job costs there is a crontab read each, so jobs are asked about one customer at a time — when that customer is looked into or moved.

Once the DNS of a site points at the new server, run `domainctl add <domain>` on the new server to get its certificate. Until the DNS moves, both servers run the same cron jobs.

On the old server it writes four files: its key pair, `migrate_key` and `migrate_key.pub`, and `migrate_known_hosts`, all in `~/.ssh` of the user running it, and `/var/lib/migrate/state.json`.

## Creating password hashes

Never store plaintext passwords. Generate a hash with:

```bash
mkpasswd --method=sha-512
```

Paste the result into `linuxusers.yml` as the `password` field.
