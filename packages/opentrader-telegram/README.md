# opentrader-telegram

Telegram groups and channels as trade signals for
[opentrader](https://github.com/sateeshkadiyala/opentrader). Two connectors:

- `telegram-user` reads any group or channel you are in, through your own account
  (MTProto, with [Telethon](https://docs.telethon.dev)). Get an API ID and hash from
  [my.telegram.org](https://my.telegram.org/apps); `opentrader connect telegram-user:me`
  asks for them and logs in once.
- `telegram` reads through a bot from @BotFather: groups it is in, channels where it is an
  admin, and calls you forward to it.

Both only read. See the main README's "Discord and Telegram groups" section for the setup.
