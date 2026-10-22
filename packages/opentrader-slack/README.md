# opentrader-slack

Alerts and the morning brief from [opentrader](https://github.com/sateeshkadiyala/opentrader)
in a Slack channel, through an
[incoming webhook](https://api.slack.com/messaging/webhooks). Make one in a Slack app
("Incoming Webhooks", then "Add New Webhook to Workspace" and pick the channel), then
`opentrader connect slack:desk`, which asks for the webhook URL without showing it and keeps
it in the OS keychain. Add a `[[notify]]` entry with `ref = "slack:desk"` to automation.toml
and try it with `opentrader notify test slack:desk`.

It only posts: there are no Approve buttons, so tickets are approved in the web UI or with
`opentrader inbox approve`. See the main README's "Notifications" section.
