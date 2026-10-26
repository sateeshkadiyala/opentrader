# opentrader-telegram

Telegram groups and channels as trade signals for
[opentrader](https://github.com/sateeshkadiyala/opentrader). Two connectors:

- `telegram-user` reads any group or channel you are in, through your own account
  (MTProto, with [Telethon](https://docs.telethon.dev)). Get an API ID and hash from
  [my.telegram.org](https://my.telegram.org/apps); `opentrader connect telegram-user:me`
  asks for them and logs in once.
- `telegram` reads through a bot from @BotFather: groups it is in, channels where it is an
  admin, and calls you forward to it. The bot also sends inbox tickets, with Approve and
  Decline buttons, and the morning brief to your private chat with it.

`telegram-user` only reads. See the "Discord and Telegram groups" and
"Approving tickets on Telegram" sections of docs/signals.md for the setup.
