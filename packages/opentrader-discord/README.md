# opentrader-discord

Discord channels as trade signals for [opentrader](https://github.com/sateeshkadiyala/opentrader),
read through a bot over the REST API. Create the bot in the
[developer portal](https://discord.com/developers/applications), turn on its Message Content
intent, invite it to the server with permission to view the channels and read their history,
then `opentrader connect discord:main`.

It can also send you alerts and the morning brief, in one channel (where it needs Send
Messages) or a direct message: see the main README's "Notifications" section. It sends
nowhere else, with no buttons and no mentions.
