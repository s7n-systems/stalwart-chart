# Upgrading

## Chart 0.11.0: Stalwart 1.4.0, Bulwark 1.26.3

Back up the data store first: Stalwart's release notes do not cover going back from 1.4 to 1.3.

**Bulwark 1.26.3 or newer is required with Stalwart 1.4.** Stalwart 1.4 follows JMAP for Calendars draft 36, where a participant has one `role` and `isOwner` instead of `roles`, and JMAP for File Storage draft 23. Older Bulwark versions save meetings on Stalwart 1.4 without their guests' roles, so optional guests become required for every other client ([bulwarkmail/webmail#2547](https://github.com/bulwarkmail/webmail/issues/2547)). Bulwark 1.26.3 works with Stalwart 1.0.3 to 1.4. The chart updates both in one upgrade; while the pods restart, an old Bulwark pod may still save a meeting to Stalwart 1.4. To rule that out, first upgrade Bulwark alone on chart 0.10.1 by setting `webmail.image.tag: "1.26.3"` and `webmail.image.digest: "sha256:2c6407a40c4a0413a7d1007978382c4076c4dba6f43d32a9a3f8b37b5eaeaf59"`, then upgrade to 0.11.0.

One step after the upgrade:

1. **Default role permissions:** default roles created before 1.4.0 lack the permissions for calendar links: `calendarLinkPublish` for users and groups, and `sysCalendarLinkGet`, `sysCalendarLinkQuery`, `sysCalendarLinkCreate`, `sysCalendarLinkUpdate` and `sysCalendarLinkDestroy` for users, groups and administrators. Upgrade with `extraEnv: {STALWART_UPDATE_ROLE_PERMISSIONS: "true"}`, wait until every pod has restarted, then upgrade again without the variable, as for 0.8.0 below. Accounts in roles of your own need the permissions added by hand.

Stalwart 1.4.0 ([release notes](https://github.com/stalwartlabs/stalwart/releases/tag/v1.4.0)):

- **New:** calendar links publish a calendar as a read-only internet calendar (ICS) at a secret address; administrators can turn them off or limit them in the `Calendar` settings. OpenPGP Web Key Directory, off by default (`webKeyDirectory` on the domain, served at the `openpgpkey` subdomain). `tlsDisableGroups` on listeners. With Exchange on, autoconfig lists EWS, so Thunderbird can offer an Exchange account.
- **JMAP for clients:** calendars follow JMAP for Calendars draft 36 and JSCalendar 25 (see Bulwark above), file storage follows draft 23, and `CalendarEvent/set` refuses invalid values such as a non-IANA `timeZone`. CalDAV and iCalendar import are unaffected.
- **Monitoring:** a request without credentials is now the event `auth.credentials-required` (`stalwart_auth_credentials_required_total`) instead of `auth.failed`. Many clients send their first request this way, so `auth.failed` counts drop: adjust alert thresholds built on them.
- **SMTP:** inbound sessions are stricter (command lines over 12,288 bytes, repeated or conflicting `MAIL FROM` and `RCPT TO` parameters, `REQUIRETLS` without TLS are refused). On listeners bound to all addresses, `local_ip` in expressions is now the address the client connected to: rules that compare it with `::` or `0.0.0.0` no longer match. MTA hooks and milters that return `disconnect` now close the session at every stage. The chart sets none of these; check your own settings and `provisioning.extraPlan`.
- **Other changes:** TLS reports name `postmaster@` the report domain by default; spam filter `trustReplies` applies only to replies that pass DMARC or come from an authenticated user; a node without a shared in-memory store logs `cluster.in-memory-store-not-shared` when other nodes share its database. FoundationDB builds lose the `libfdb_c` backend, which the chart's image does not use.
- **Security fixes:** outbound delivery verifies the TLS handshake signature of servers checked with DANE (before, a server on the network path could present the real server's certificate without its private key); stricter WebDAV locks and header parsing; hidden guest lists and the rights to answer and invite are enforced everywhere; iCalendar and vCard names can no longer add lines.

Bulwark 1.26.3 ([release notes](https://github.com/bulwarkmail/webmail/releases/tag/1.26.3)):

- **Stalwart 1.4 support:** guests keep their roles (optional, chair, informed only) when meetings are edited, imported or exported; invitations show the guest count again; meetings with guests can be created in calendars shared with you. Files with names a Mac wrote with umlauts can be uploaded, renamed and copied, and **Empty trash** no longer stops at a folder another program marked.
- **Security fix:** with a shared mailbox, opening, moving, deleting or answering a search result limited to a folder of another account could act on the wrong message; **File in folder** on a reply could file another message.
- **Tell users:**
  - If they use a shared mailbox and limited a search to one of its folders with **Search in** since Bulwark 1.9.0: **Move** on a result could have put one of their own messages into the shared mailbox, and **Delete** one into their Trash, or the other way round. Look through those folders before emptying Trash.
  - If they used **File in folder** on a reply since 1.22.0 and opened another account's folder before the reply went out, another message may have been filed. Look through the folders they filed replies to.
  - If the server already ran Stalwart 1.4 with an older Bulwark: optional guests, chairs and informed-only guests of meetings from other programs that were edited or imported in Bulwark may be required now; set them again. For meetings made in Bulwark, other programs see optional guests as required: set them to required and save, then to optional and save.
## Chart 0.10.1: Bulwark 1.26.2

Bulwark 1.26.2 ([release notes](https://github.com/bulwarkmail/webmail/releases/tag/1.26.2)) is a security release: settings, connected plugin accounts, the backup of the account list, booking pages and polls are now kept under the name the mail server reports for a sign-in. It also repairs two faults of 1.26.1: filter rules written in an older form ran twice, and plain mail lost its light text in dark mode behind some proxies.

Admins have nothing to do. Tell users:

- **Filters:** if they saved their filters with 1.26.1, open the Filters page and save once more.
- **Sign-in through an identity provider** (`webmail.oauth`) where the user name at the mail server is not the email address: connect plugin accounts again, save the account list again, and make booking pages and polls again and send the new links. Old booking links keep working for guests for up to 30 days, but nobody sees what comes in there. Password sign-ins are not affected.

## Chart 0.10.0: Stalwart 1.3.2, Bulwark 1.26.1

Stalwart 1.3.2 ([release notes](https://github.com/stalwartlabs/stalwart/releases/tag/v1.3.2)) needs no chart changes. One step after the upgrade:

1. **Spam filter rules:** update the rules once, so links rewritten by services such as Microsoft Defender Safe Links are checked for phishing by their original destination: `stalwart-cli create Task/SpamFilterMaintenance --field maintenanceType=updateRules`.

Other changes in Stalwart 1.3.2:

- **New:** attendees can propose a new meeting time (iTIP `COUNTER`, also from Outlook, EWS and ActiveSync); files on calendar items and tasks over EWS, MAPI and ActiveSync; EWS scheduled send for Outlook for Mac; a JSON API on the ActiveSync endpoint to list, wipe and remove devices.
- **Changed defaults:** the maximum request size is 64 MiB (was 50 MiB); `Email.maxHeaderSize` is capped at 1 MiB; a message to an unknown local recipient is delivered to the others, and the sender gets a non-delivery report.
- **OAuth:** dynamically registered clients that ask for full access must sign in through the browser instead of the device authorization grant.
- **Security fixes:** app passwords and API keys created for another account are checked against that account's permissions; Sieve variable modifiers and `notify` are limited; JMAP `/set`, `Blob/upload` and contact and calendar conversion no longer take quadratic time.

stalwart-cli 2.0.2 ([release notes](https://github.com/stalwartlabs/cli/releases/tag/v2.0.2)) signs in through the browser instead of a device code when you use OAuth with its own client. The provisioning Job uses Basic auth and is not affected.

Bulwark 1.24.0 to 1.26.1 ([1.24.0](https://github.com/bulwarkmail/webmail/releases/tag/1.24.0), [1.25.0](https://github.com/bulwarkmail/webmail/releases/tag/1.25.0), [1.25.1](https://github.com/bulwarkmail/webmail/releases/tag/1.25.1), [1.25.2](https://github.com/bulwarkmail/webmail/releases/tag/1.25.2), [1.26.0](https://github.com/bulwarkmail/webmail/releases/tag/1.26.0), [1.26.1](https://github.com/bulwarkmail/webmail/releases/tag/1.26.1)):

- **Translation (1.24.0):** message text no longer goes to the public MyMemory service. Without your own LibreTranslate, translation is off. To keep it, set `LIBRETRANSLATE_URL` in `webmail.extraEnv`.
- **Plugins (1.24.0):** the new versions of the official plugins need Bulwark 1.24 or newer. Update Bulwark first, then the plugins.
- **On/off settings (1.26.1):** `1`, `yes`, `on` and `TRUE` now count as on, and `0` as off. The chart writes `true` and `false`, so nothing changes for settings it sets. Check settings you set in `webmail.extraEnv`; `COOKIE_SECURE` still needs exactly `true` and `SHARED_STORE_EXPORT` exactly `1`.
- **Custom servers (1.26.1):** with `ALLOW_CUSTOM_JMAP_ENDPOINT`, people signed in only at a server you didn't configure no longer get your plugins, themes, company calendars or organisation settings. Add the server to `JMAP_SERVERS` to give them back.
- **Sign-in limit (1.26.1):** an IPv6 /64 counts as one client. If an office gets held, add its prefix to `LOGIN_RATE_LIMIT_ALLOWLIST`.
- **Extension directory (1.26.0):** your own directory on a private address needs `EXTENSION_DIRECTORY_URL`, or `EXTENSION_DIRECTORY_ALLOW_PRIVATE=true` when it is saved in the admin console or redirects to another private address.
- **Policy (1.26.0):** rules and company calendars for a domain or group apply only to logins at a mail server you configured.
- **New:** tabs as a third interface layout (1.26.0), unified folders across accounts, reply with attachments and Apple Mail flag colours (1.25.0), plugins drawn by Bulwark itself and Team week and month views (1.24.0). The installer and automatic updater of 1.25.0 are for Debian and Ubuntu hosts only; on Kubernetes the chart's image pin still decides the version.
- **Security fixes:** a crafted mail subject could become live Sieve code after **Create rule** (GHSA-r8v3-4qf2-r9vw); anyone could stop the webmail server without an account through a sender's logo certificate (GHSA-8wj9-vc47-pc82); with several accounts in one browser, another account's mailbox could open under the selected one's name; a crafted mail could freeze the tab in dark mode.

## Chart 0.9.1: WebUI Job checks

No action needed. Two fixes for `webui.pinned: true`:

- **Tag without its digest:** the pods name the bundle file after `webui.image.tag` but get the bundle of `webui.image.digest`. A tag changed alone filed the old bundle under the new version's name. The WebUI Job now compares the tag with the version in the bundle's manifest and fails before any change when they differ; set the digest of that tag, or clear it to follow the tag.
- **Autoscaling:** the Job read the replica count once, before it checked every pod. If the HorizontalPodAutoscaler scaled in while it waited, the removed pod never answered and the Job timed out. It now reads the count again between checks.

## Chart 0.9.0: Stalwart 1.3.1, Bulwark 1.23.0, WebUI 2.3.1

Back up the data store first: Stalwart's release notes do not cover going back from 1.3 to 1.2. Stalwart 1.3 needs two steps after the upgrade:

1. **Default role permissions:** default roles created before 1.3.0 lack the permissions for booking pages, meeting polls and video providers (`sysBooking*`, `sysBookingPage*`, `sysBookingProfile*`, `sysBookingSlot*`, `sysPoll*`, `sysPollResponse*`, `sysVideoProvider*`). Upgrade with `extraEnv: {STALWART_UPDATE_ROLE_PERMISSIONS: "true"}`, wait until every pod has restarted, then upgrade again without the variable, as for 0.8.0 below. Accounts in roles of your own need the permissions added by hand.
2. **WebUI 2.3:** the WebUI manages booking pages, polls and video providers only from 2.3.0 on. Create the action Update applications under Management > Actions in the WebUI, or run `stalwart-cli create Action/UpdateApps`. With `webui.pinned: true`, the chart installs 2.3.1 on every pod by itself.

Stalwart 1.3.0 and 1.3.1 ([1.3.0](https://github.com/stalwartlabs/stalwart/releases/tag/v1.3.0), [1.3.1](https://github.com/stalwartlabs/stalwart/releases/tag/v1.3.1)):

- **Booking pages, meeting polls and video meetings** (Zoom, BigBlueButton, Jitsi, Galène, MiroTalk, OpenVidu or a URL template), managed in the WebUI.
- **New public paths:** `/book`, `/poll`, `/video` and `/rsvp`. The chart routes every path to Stalwart by default; if you narrowed `ingress.hosts[].paths` or `gatewayAPI.httpRoute.paths`, add these.
- **RSVP links** now use `/rsvp#i=...`. Links in invitations sent before 1.3.0 (`/calendar/rsvp`) keep working until they expire (90 days by default).
- **Removed settings:** the OpenID Connect directory's `trustedProvider` (list the issuer's host name or address in the system setting `tenantTrustedDestinations` instead) and the calendar's `httpRsvpUrl`. The chart sets neither; remove them from `provisioning.extraPlan` if you set them there.
- **Other changes:** calendar `maxAttendees` defaults to 100 (was 20) unless set; new ACME certificate keys use ECDSA P-384; turning off `enable` on a domain now stops it from receiving mail and signing in.
- **Security fixes:** tenant administrators no longer see other tenants' principals and free/busy; a mailbox sharee can no longer grant rights it does not hold; Sieve regex, wildcard and substring tests can no longer take time quadratic in the message size; cross-origin sign-in requests can no longer get visitors banned; trace logs redact credentials; the image ships its distribution's security updates.

Bulwark 1.23.0 ([release notes](https://github.com/bulwarkmail/webmail/releases/tag/1.23.0)):

- **Needs Stalwart 1.0.3 or newer**, which every chart version since 0.4.0 ships.
- **Removed setting:** `LOGIN_SHOW_VERSION`; the login page never shows the version now. Remove it from `webmail.extraEnv` if you set it.
- **Admin dashboard:** sign-in through single sign-on, admin groups from the identity provider (`ADMIN_GROUPS`, `ADMIN_GROUPS_CLAIM`) and switching off the shared admin password (`ADMIN_PASSWORD_LOGIN=false`), set in Admin > Authentication or through `webmail.extraEnv`.
- **Booking pages and meeting polls** in the calendar are off by default; turn them on with `BOOKING_PAGES_ENABLED` and `MEETING_POLLS_ENABLED` in `webmail.extraEnv`.
- **Plugins** are signed with a post-quantum hybrid key that Bulwark keeps in its data or the shared store. With `webmail.adminConfigReadonly`, plugins are signed with Ed25519 alone.
- **Support licence:** kept in `/app/data/license`, on the chart's data volume when `webmail.persistence` is on.
- **Security fixes:** a plugin's requests and saved credentials stay with the signed-in login, a server kept for extra accounts can no longer sign the browser in, links to message parts in conversation view go through the attachment check, and the login page no longer tells visitors the version.

## Chart 0.8.0: Stalwart 1.2.4, Bulwark 1.22.2, WebUI 2.2.0

Stalwart 1.2 needs three steps after the upgrade:

1. **Default role permissions:** on servers first installed before 1.2.0, the default roles lack the permissions for mail rules, blocked and safe senders and calendar settings (`sysMailRule*`, `sysBlockedSender*`, `sysSafeSender*`, `sysCalendarSettings*`) and, for administrators, Exchange (`sysExchangeGet`, `sysExchangeUpdate`); servers first installed before 1.2.4 also lack branding and messaging gateways for administrators (`sysBrandingGet`, `sysBrandingUpdate`, `sysMessagingGateway*`). Without them, users cannot manage these and the WebUI hides them. Upgrade with `extraEnv: {STALWART_UPDATE_ROLE_PERMISSIONS: "true"}`, wait until every pod has restarted, then upgrade again without the variable: while it is set, every start adds back permissions that an administrator removed from a default role on purpose. Pods restart one at a time, so the first pod updates the roles and the others find nothing to add. Accounts in roles of your own need the permissions added by hand.
2. **WebUI 2.2.0:** Stalwart keeps the WebUI it downloaded from GitHub for up to 90 days, which lacks the editors for mail rules, blocked and safe senders, working hours and branding. Create the action Update applications under Management > Actions in the WebUI, or run `stalwart-cli create Action/UpdateApps`. With the new `webui.pinned: true` (see the README's [WebUI](../README.md#webui)) and provisioning credentials, the chart installs 2.2.0 on every pod by itself instead.
3. **Spam filter rules (1.2.2):** update the rules once, so the new QR code checks are scored: `stalwart-cli create Task/SpamFilterMaintenance --field maintenanceType=updateRules`.

Stalwart 1.2.1 to 1.2.4 ([1.2.1](https://github.com/stalwartlabs/stalwart/releases/tag/v1.2.1), [1.2.2](https://github.com/stalwartlabs/stalwart/releases/tag/v1.2.2), [1.2.3](https://github.com/stalwartlabs/stalwart/releases/tag/v1.2.3), [1.2.4](https://github.com/stalwartlabs/stalwart/releases/tag/v1.2.4)):

- **Branding (1.2.4):** server, tenant and domain brands (logos, colours, font, footer, links, translations) for the WebUI, the login and consent pages and invitation emails, under Settings > Branding with WebUI 2.2.0. The `logo` of the Enterprise settings, tenants and domains moves into their brands on first start. The chart's `enterprise.logo` is gone (see the chart changes below).
- **Renamed or removed settings:** SMTP relay routes with `authUsername` and `authSecret` need their credentials entered again in the new `auth` setting (1.2.2); `archiveDeletedItemsFor` is now `archiveDeletedEmailsFor` (1.2.3); the calendar `emailTemplate`, alarm `template` and `httpRsvpTemplate` overrides are removed and `emailAlert` is now `channel` (1.2.4). The chart sets none of these; update them if you set them in `provisioning.extraPlan` or elsewhere.
- **New:** online backups of RocksDB and SQLite, a mirrored blob store, `SIGHUP` reloads certificates and settings (1.2.2); archived calendar events, contacts, files and Sieve scripts that can be restored (1.2.3); alert channels and messaging gateways (1.2.4).
- **Security fixes** in IMAP, JMAP, WebDAV, Exchange and report parsing, among them: app passwords and API keys can no longer change the account password, mailbox names can no longer inject IMAP responses, open sessions end when their grant is revoked, and crafted DMARC, TLS and ARF reports or PDF attachments can no longer exhaust memory.

Also new in Stalwart 1.2.0 ([release notes](https://github.com/stalwartlabs/stalwart/releases/tag/v1.2.0)):

- **Exchange protocols** (off by default): MAPI over HTTP for Outlook, EWS for Apple Mail, Calendar and Contacts, ActiveSync for phones, and Autodiscover. Turn them on with the new `exchange.enabled: true`; see the README's [Exchange clients](../README.md#exchange-clients) for the `autodiscover` host and proxy timeouts. With `adminAccount`, do step 1 first: the default administrator role of an older server lacks `sysExchangeUpdate`, and the provisioning Job fails without it.
- **Mail rules, junk e-mail lists, working hours, resource accounts and read receipts.** Mail rules and the vacation response are compiled into one read-only Sieve script named `managed`.
- **FoundationDB:** the standard image now connects to FoundationDB itself, and the `stalwartlabs/stalwart-foundationdb` image is no longer published. If you set `image.repository` to it for a FoundationDB `config`, return to the default image.
- **Security fixes:** role managers can no longer grant themselves permissions through parent roles; open IMAP, POP3, ManageSieve, WebSocket and EventSource sessions end when an account's permissions or password change; limits per IMAP command; auto-ban and rate limits per IPv6 /64.
- **Several replicas:** access tokens are accepted on every pod at once, and pods that miss a cluster event reload their settings instead of keeping stale ones until a restart.

Bulwark 1.21.3 ([release notes](https://github.com/bulwarkmail/webmail/releases/tag/1.21.3)):

- **Sender check:** the sender warnings, sender logos and invitation trust use only the `Authentication-Results` header that the receiving Stalwart wrote. If a filtering gateway in front of Stalwart writes the results you rely on, list its hostname in `webmail.extraEnv.TRUSTED_AUTHSERV_IDS` (comma-separated) or under Admin > Server > Sender check; otherwise its results give no verdict.
- **Request bodies in memory** are capped at 128 MB by default (`REQUEST_BODY_BUDGET_MB`, 0 for no cap); past it, uploads are answered 503 until others finish. With a memory limit in `webmail.resources`, keep it well above the cap, or lower the cap through `webmail.extraEnv`.
- **New optional setting:** `LOGIN_FORGOT_PASSWORD_URL` adds a "Forgot your password?" link to the login page.
- The image runs on Node 26, with the same user (UID 1001) and paths, so the chart's security context and volumes are unchanged.

Bulwark 1.22.0 ([release notes](https://github.com/bulwarkmail/webmail/releases/tag/1.22.0)):

- **Stalwart 1.2:** app passwords can be created again when the sign-in token holds less than the account, and filters work next to the auto-reply, which Stalwart 1.2 keeps in its `managed` script. An auto-reply set before the update moves over the next time it is saved.
- **Security:** Next.js 16.4.6, which fixes seven moderate advisories.
- **Team mailboxes** (off until an admin turns them on under Admin > Team mailboxes): notes, mentions and assignments in group mailboxes, kept in a "Team notes" folder of the group mailbox.
- **Remote pictures through this server** (Admin > Features and settings, off by default): the webmail pods fetch remote pictures of mail themselves, so they need egress to the internet if you turn it on.
- **Internal JMAP URL** (Admin > Server > JMAP servers): Bulwark's server can reach Stalwart at another URL than browsers. If you set `webmail.jmapServerUrl` to the public URL, enter the management Service there (`http://<release>-management:<management.servicePort>`) to keep the server's own requests inside the cluster. With `jmapServerUrl` empty, both already use that Service.
- **New optional settings** for `webmail.extraEnv`: `LOGIN_RATE_LIMIT_ALLOWLIST` exempts addresses and networks from the cap on failed sign-ins (only behind a proxy that sets `X-Forwarded-For`, as for `webmail.trustedProxyDepth`), and `NOTIFICATION_BADGE_URL` sets the Android status bar mark for push notifications.

Bulwark 1.22.1 and 1.22.2 ([1.22.1](https://github.com/bulwarkmail/webmail/releases/tag/1.22.1), [1.22.2](https://github.com/bulwarkmail/webmail/releases/tag/1.22.2)):

- **Security:** with `OAUTH_ONLY`, every password sign-in is refused, also app passwords sent for settings sync; revoking an app password ends its settings access within 15 minutes; links in mail are checked in Safari as in other browsers.
- **New optional settings** for `webmail.extraEnv`: `PLUGIN_FRAME_SUBDOMAIN` serves privileged plugins from `<label>.<webmail host>` (add the name to DNS and the certificate first), and `ICAL_ALLOWED_LOCAL_ORIGINS` lets iCal subscriptions reach the listed local addresses.
- **Branding:** button colours per domain under Admin > Branding. The chart's `webmail.branding` is unchanged.

Chart changes:

- **Blob encryption key:** Stalwart 1.2.3 resolves plan references in `blobEncryptionKey`, so the provisioning Job now points Email and FileStorage at the chart's key itself, and the reconcile Job no longer does. Nothing changes for a running server: the reference names the same key. With `encryption.blobKey.existingSecret` set, `email: false` or `fileStorage: false` now clears that setting even when it names a key of your own.
- **`webmail.telemetry.enabled`** now defaults to `null`: Bulwark has made telemetry opt-in, off on a new install until an administrator switches it on in its admin page, so the old default `true` switched nothing on. `true` now locks telemetry on (`BULWARK_TELEMETRY=on`); `false` still locks it off. If you set `true` explicitly, remove it unless you want telemetry sent.
- **Removed `enterprise.logo`:** Stalwart 1.2.4 has no Enterprise logo any more. A logo the chart set before stays in place: Stalwart moves it into the server brand on first start, where you change it under Settings > Branding. Remove the value; the chart's schema rejects it.
- **WebUI from an image (opt-in):** new `webui` values. `webui.pinned` is `false` by default, which keeps Stalwart's own behaviour of downloading the WebUI from GitHub. With `pinned: true` and provisioning credentials, an init container copies the bundle from `webui.image` into each pod, and a new WebUI Job (after install, upgrade and `helm rollback`) points Stalwart at it once every pod has it, then checks what each pod serves. With credentials and `pinned: false`, the WebUI Job only undoes a pin of an earlier release and otherwise changes nothing.
- **Rollout strategy:** while the WebUI is pinned, the chart refuses `updateStrategy.type: OnDelete` and `rollingUpdate.partition` above 0, also when nothing else is provisioned: the WebUI Job only switches after a complete rollout. Use `RollingUpdate`, or leave `webui.pinned` at `false`.
- **Rolling back to 0.7.x:** chart 0.7.x has no WebUI Job, so a rollback to it leaves Stalwart's URL on the bundle file that its pods no longer get. Upgrade with `webui.pinned: false` first, then roll back.
- New `exchange` values: `enabled`, `maxHeartbeatSeconds` and `maxDevices`, applied by the provisioning Job. All are null by default, which leaves Stalwart's stored settings alone; `enabled: false` turns the protocols off.
- New `gatewayAPI.httpRoute.timeouts` for the HTTPRoute rule (`request`, `backendRequest`), for example for ActiveSync's long requests. Empty by default, which leaves the Gateway's defaults.

## Chart 0.7.1: stalwart-cli 2.0.0

No steps are needed. The provisioning Job and the certificate reload CronJob run `stalwart-cli` 2.0.0, which leaves Stalwart in the same state as 1.0.14 for the chart's settings. Only the log wording changed, e.g. `Done: 11 updated, 6 created` instead of `Done: 0 destroyed, 11 updated, 6 created (0 failed)`. If `provisioning.extraPlan` has failing entries, their errors now span indented lines. See the [release notes](https://github.com/stalwartlabs/cli/releases/tag/v2.0.0).

The reconcile Job no longer locks and rewrites a system account's Secret when its credential is already in place, so an upgrade that changes nothing about the accounts leaves their Secrets untouched.

## Chart 0.7.0: administrator account

No steps are needed. New: `adminAccount`, an administrator for the chart's Jobs without a static password. See [Administrator account](../README.md#administrator-account).

To switch a running release from `recoveryAdmin` (and `provisioning.existingSecret` or `.password`) to `adminAccount`:

1. In the same upgrade, set `recoveryAdmin.enabled: false` and `adminAccount.enabled: true`. The provisioning credentials are no longer used.
2. The bootstrap Job restarts Stalwart twice: once with a temporary recovery administrator, once without it.
3. Afterwards, the old administrator password no longer works. Delete it from your Secrets, and remove `STALWART_RECOVERY_ADMIN` from any Secret loaded through `existingSecret`.
4. Clients that used the old administrator, such as a provisioning connector, need an entry in `adminAccount.clients`. They then log in as `<name>@<domain>` at `http://<fullname>-admin:8081`, with the password from their Secret.

## Chart 0.6.2: Stalwart 1.1.1

No steps are needed for the chart. Stalwart 1.1.1:

- **Masked email addresses** no longer need an Enterprise license. Bulwark 1.21.2 detects them and lists them under Settings > Password & sign-in, where users create, describe, disable and delete them. Mail to an active masked address is delivered to its account.
- **Security fixes:** IMAP request memory limits, a sandboxing `Content-Security-Policy` for WebDAV file downloads, and queued messages visible only to the sender's tenant. See the [release notes](https://github.com/stalwartlabs/stalwart/releases/tag/v1.1.1).

## Chart 0.6.1: autoscaling checks, existingClaim

No steps are needed, except in one case: CPU and memory autoscaling (`autoscaling` or `webmail.autoscaling` with a utilization target) now requires `resources.requests` for that resource on every sidecar and native sidecar (`extraInitContainers` with `restartPolicy: Always`). Rendering fails without them. Such a configuration never scaled: Kubernetes cannot compute the utilization when a container in the pod lacks the request. Add the requests, or scale on raw `metrics`.

New: `persistence.existingClaim` mounts an existing claim instead of the claim template (one replica only), `webmail.topologySpreadConstraints`, and a NOTES.txt warning for credentials set as plain values.

### Switching a running release to `persistence.existingClaim`

A new installation can use `existingClaim` directly. A release that already runs with `persistence.enabled` has a StatefulSet with a claim template, which Kubernetes does not allow to change: a plain `helm upgrade` with `existingClaim` fails. Recreate the StatefulSet without touching the pod or its volume. The claim the template created is named `data-<fullname>-0`, e.g. `data-stalwart-0`. Here `<fullname>` is `stalwart` and the namespace `mail`:

1. Back up the data store.
2. Make sure deleting the StatefulSet cannot delete the claim. With `persistence.retentionPolicy.whenDeleted: Delete`, first upgrade with `Retain` (or remove the setting) and wait until the claim has no owner:

   ```sh
   kubectl -n mail get pvc data-stalwart-0 -o jsonpath='{.metadata.ownerReferences}'   # must print nothing
   ```

   If you also want to keep the volume when the claim itself is ever deleted, set its PersistentVolume's reclaim policy to `Retain`:

   ```sh
   kubectl patch pv "$(kubectl -n mail get pvc data-stalwart-0 -o jsonpath='{.spec.volumeName}')" \
     -p '{"spec":{"persistentVolumeReclaimPolicy":"Retain"}}'
   ```

3. Delete only the StatefulSet object; the pod keeps running and the claim stays:

   ```sh
   kubectl -n mail delete statefulset stalwart --cascade=orphan
   ```

4. Upgrade with the claim, using the same values otherwise:

   ```sh
   helm upgrade stalwart oci://ghcr.io/s7n-systems/charts/stalwart --version 0.6.1 -n mail -f my-values.yaml \
     --set persistence.existingClaim=data-stalwart-0
   ```

   The new StatefulSet adopts the running pod and replaces it once, now mounting the claim directly.

The reverse direction, from `existingClaim` back to the claim template, needs the same recreation (steps 3 and 4 without the `--set`). The template adopts an existing claim only if it is named `data-<fullname>-0`.

## Chart 0.6.0: Bulwark 1.21.2, TLS from cert-manager, helm test

Bulwark 1.21.2 fixes about 20 security advisories. Check these before upgrading:

- **Shared store** (`webmail.sharedStore`): Bulwark refuses a store URL without a password and answers every request with 503 until it has one. Put the password in the URL (`redis://:<password>@host:6379/0`), or set the new `webmail.sharedStore.allowNoPassword: true` if only the webmail pods can reach the store. The chart now fails rendering for a password-less `sharedStore.url`; it can't check a URL in `existingSecret`.
- **Admin dashboard**: only superusers of the server in `JMAP_SERVER_URL` can open it as Stalwart admins. With the chart's single server nothing changes; servers added through `JMAP_SERVERS` in `webmail.extraEnv` need `"adminAccess": true`.
- **Single sign-on with several sign-in servers** (`JMAP_SERVERS` or custom servers in `webmail.extraEnv`): each provider's issuer must match the address it was discovered at; set `oauth.issuerUrl` per server, or `webmail.oauth.issuerUrl`. The chart's default single server keeps working.

The Python helper image's digest is refreshed too (only its riscv64 image changed).

New, off or without effect by default:

- `tls`: Stalwart's default certificate from a Secret, optionally issued by a cert-manager Certificate (`tls.certManager`), with the certificate reload CronJob switched on automatically. It replaces the README's earlier recipe with `extraVolumes` and `provisioning.extraPlan`; that recipe also needed `hostname`, since Stalwart only accepts a default certificate together with the default hostname. To move to `tls`, remove the volume, mount and the two plan entries, then set `tls.enabled` and `tls.secretName` to the existing Secret. The certificate is matched by its file path, so with the recipe's path `/etc/stalwart/tls` the existing object is updated, not duplicated.
- `helm test <release>` runs a pod that checks the management endpoint, each port in `service.ports` and the webmail. Disable it with `tests.enabled: false`. With `networkPolicy.mail.from` or `networkPolicy.webmail.from` set, the policies now also admit the test pod.
- `sidecars`, `priorityClassName` (both also under `webmail`), `persistence.retentionPolicy` and `service.loadBalancerClass` (also `webmail.service.loadBalancerClass`).
- `NOTES.txt` after install and upgrade, and Artifact Hub metadata in `Chart.yaml`.

## Chart 0.5.0: webmail branding, Stalwart Enterprise settings

No steps are needed: the new values are off or empty by default.

- New `webmail.branding`: Bulwark's logos, icons, colours and login page, with logo files served from a ConfigMap at `/branding/custom/<name>`. It replaces branding variables in `webmail.extraEnv` (`FAVICON_URL`, `APP_LOGO_*`, `LOGIN_LOGO_*`, `LOGIN_LAYOUT`, `LOGIN_BACKGROUND_*`, `LOGIN_COMPANY_NAME`, `DOMAIN_BRANDING` and others); variables left in `extraEnv` still take precedence. See the README's [Branding](../README.md#branding).
- New `enterprise` for Stalwart Enterprise edition settings, which need a paid license: the license from a Secret (`enterprise.apiKey` or `enterprise.licenseKey`) and the WebUI's default logo (`enterprise.logo`). A license already entered in the WebUI stays in place; set one of the keys only to manage it from a Secret. See the README's [Enterprise edition](../README.md#enterprise-edition).

## Chart 0.4.0: Stalwart 1.1.0, Bulwark 1.21.1

Stalwart 1.0.3 and 1.1.0:

- **Default role permissions:** on servers first installed before 1.1.0, the default roles lack the permissions added since 1.0.0, including those for symmetric keys (1.0.3) and passkeys (1.1.0). Install or upgrade once with `extraEnv: {STALWART_UPDATE_ROLE_PERMISSIONS: "true"}`, wait for the pods to restart, then remove the variable. This replaces the manual `x:Role/set` call in the 0.3.0 notes.
- **OAuth scopes:** apps other than the Stalwart WebUI that sign in through OAuth need the new scopes `urn:stalwart:oauth:scope:security`, `urn:stalwart:oauth:scope:settings` or `urn:stalwart:oauth:scope:full` to manage passwords, app passwords, API keys and account settings. `OAuthClient.firstParty` no longer exists. For Bulwark with `webmail.oauth`, set `webmail.oauth.extraScopes` and allow the scopes on its client, as described in the README's webmail section; without them, mail works after an OAuth sign-in, but Settings > Password & sign-in and the admin console fail. Bulwark 1.21 requests the configured scopes correctly, also from providers such as Pocket ID ([bulwarkmail/webmail#1527](https://github.com/bulwarkmail/webmail/issues/1527)).
- **Passkeys (1.1.0):** accounts in the internal directory can sign in with passkeys on Stalwart's login page. The relying party is the host of Stalwart's public URL, so the WebUI must be served on that host or a subdomain of it.

Bulwark 1.21:

- Mail, calendars and contacts can be kept offline in an encrypted database on the device; admins cap or wipe it per device. The Bulwark desktop app (beta) needs 1.21 on the server for its desktop features.
- New settings, set through `webmail.extraEnv` (or Admin > Branding): login page layout and background (`LOGIN_LAYOUT`, `LOGIN_BACKGROUND_*`), `BROWSER_SESSION_SIGN_IN` (needs `webmail.sessionSecret`), `DESKTOP_BROWSER_SIGN_IN` and `ACCOUNT_MANAGEMENT_URL`.
- Undo send is on by default.

Chart changes:

- The webmail runs as UID/GID 1001, the image's own `nextjs` user, instead of 1000. Existing volumes need no step on storage that applies `fsGroup` (most block storage): Kubernetes changes the volume's group to 1001 on the next start. On storage that ignores `fsGroup`, such as many NFS setups, change the owner of the volume's files to 1001 first, or keep `webmail.podSecurityContext.runAsUser`, `runAsGroup` and `fsGroup` at 1000.
- New `networkPolicy` (off by default): ingress NetworkPolicies for the Stalwart and webmail pods. See the README's Security section.
- New `webmail.extraInitContainers`, `webmail.persistence.existingClaim` and `webmail.oauth.passwordFallback` (Bulwark's `OAUTH_PASSWORD_FALLBACK_ENABLED`).
- New webmail values for settings previously set through `webmail.extraEnv`: `trustedProxyDepth`, `logFormat`, `logLevel`, `oauth.endSession`, `oauth.endSessionUrl` and `oauth.postLogoutRedirectUri`. Variables in `webmail.extraEnv` and `webmail.extraEnvVars` now replace the chart's own instead of being added a second time, as for Stalwart.
- New `encryption.blobKey` and `blobStore.compression` for Stalwart 1.0.3's blob encryption and Zstandard compression. See the README's [Blob encryption and compression](../README.md#blob-encryption-and-compression). If the provisioning account is not a superuser, update the role permissions (above) first: older default administrator roles lack the permissions for symmetric keys and the `BlobRecode` task.

See the upstream release notes of Stalwart [1.0.3](https://github.com/stalwartlabs/stalwart/releases/tag/v1.0.3) and [1.1.0](https://github.com/stalwartlabs/stalwart/releases/tag/v1.1.0), and Bulwark [1.21.0](https://github.com/bulwarkmail/webmail/releases/tag/1.21.0) and [1.21.1](https://github.com/bulwarkmail/webmail/releases/tag/1.21.1).

## Chart 0.3.0: Stalwart 1.0.2, Bulwark 1.20.0

Chart changes:

- Replace `email.provision` with `encryption.provision`, and `email.encryptAtRest` with `encryption.atRestEnable`. The chart rejects the old `email` block. `encryptOnAppend` is now configured per account, outside this chart.
- Multiple webmail replicas now require `webmail.sharedStore` (Redis protocol); a shared volume is insufficient. Follow the [staged migration](../README.md#moving-an-existing-installation-onto-a-store) to import the old volume with one replica before scaling. Preserve the existing session secret.
- `webmail.persistence.size` defaults to 1Gi (was 2Gi). Keep the current PVC size on upgrades: Kubernetes cannot shrink it. Use the new `webmail.persistence.annotations` to retain the old PVC after migration.
- Bulwark has a writable `/app/.next/cache`. Startup and liveness use `/api/health/live`; readiness uses `/api/ready`, which checks the store without depending on Stalwart's availability.

For servers upgraded from an earlier Stalwart release:

1. **Re-enable encryption at rest per account.** The upgrade disables account encryption until the user or an administrator selects the account's public key again. New messages are not encrypted at rest in the meantime; existing keys and encrypted messages are preserved.
2. **Disable encryption at rest again if you had turned it off server-wide.** The new `Encryption.atRestEnable` defaults to true. Set `encryption.atRestEnable: false` with `encryption.provision: true`.
3. **Grant the administrator role the new permissions.** Existing roles do not gain the new permissions automatically, so the encryption administration sections stay hidden. Call `x:Authentication/get` with `"ids": ["singleton"]` and identify the System Administrator role in `defaultAdminRoleIds` using `x:Role/get`. Replace `ROLE_ID` below and apply this patch once through the management Service (`kubectl port-forward svc/<fullname>-management 8080:8080`):

   ```sh
   curl -u admin:PASSWORD -H 'Content-Type: application/json' http://localhost:8080/jmap/ -d '{
     "using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"],
     "methodCalls": [["x:Role/set", {"update": {"ROLE_ID": {
       "enabledPermissions/sysEncryptionGet": true,
       "enabledPermissions/sysEncryptionUpdate": true,
       "enabledPermissions/sysExternalPublicKeyGet": true,
       "enabledPermissions/sysExternalPublicKeyCreate": true,
       "enabledPermissions/sysExternalPublicKeyUpdate": true,
       "enabledPermissions/sysExternalPublicKeyDestroy": true,
       "enabledPermissions/sysExternalPublicKeyQuery": true,
       "enabledPermissions/sysSmimeTrustAnchorGet": true,
       "enabledPermissions/sysSmimeTrustAnchorCreate": true,
       "enabledPermissions/sysSmimeTrustAnchorUpdate": true,
       "enabledPermissions/sysSmimeTrustAnchorDestroy": true,
       "enabledPermissions/sysSmimeTrustAnchorQuery": true,
       "enabledPermissions/taskExternalPublicKeyMaintenance": true
     }}}, "0"]]
   }'
   ```

4. **Check custom provisioning plans for DKIM2.** The composite post-quantum `ML-DSA-44` + `Ed25519` DKIM2 algorithm was replaced by pure `ML-DSA-44`.

See the upstream [release notes](https://github.com/stalwartlabs/stalwart/releases/tag/v1.0.2) and the [encryption at rest documentation](https://stalw.art/docs/encryption/at-rest).

## Chart 0.2.1: Stalwart 1.0.1

- Metric names changed. Prometheus metrics now start with `stalwart_` and use unit and `_total` suffixes. Update your dashboards and alerts.
- `OTEL_*` environment variables no longer work. Configure OpenTelemetry with the `serviceName`, `serviceNamespace` and `resourceAttributes` settings instead.
- The chart's settings are unchanged.

## Stalwart 1.0

This chart targets Stalwart 1.0. It does not retain compatibility with older Stalwart releases.

Before upgrading a 0.16 installation:

1. Back up the database, blob store, configuration and Kubernetes Secrets. Test restoration.
2. Follow the upstream [migration instructions](https://github.com/stalwartlabs/stalwart-migrate) for the data and settings.
3. Rewrite custom provisioning plans for the 1.0 schema. See the upstream [schema changes](https://github.com/stalwartlabs/stalwart-migrate/blob/main/SCHEMA_CHANGES.md).
4. Review external-directory authentication. System accounts use Stalwart-generated app passwords; their consumers must adopt the resulting Secret values.
5. Test sign-in, sending and receiving mail before directing production traffic to the new installation.

Helm rollback does not revert the database or settings written by provisioning. Returning to an older application version requires its matching backup and configuration.

See [reconciliation](reconciliation.md) before changing system-account Secret ownership.
