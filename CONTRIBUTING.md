# Contributing to CellNative

Thanks for helping. [docs/HELP-WANTED.md](docs/HELP-WANTED.md) lists what needs doing, and
[docs/sending-a-log.md](docs/sending-a-log.md) says how to send a report we can act on. A few ground rules:

- **No game content, ever.** Do not attach or link game files, dumps, decrypted EBOOTs, keys, firmware or
  copyrighted assets in issues or pull requests. Logs, descriptions and screenshots of your own runs are fine.
- **Game reports:** open an issue with the game's title ID (e.g. BLUS30849), your phone and GPU, the
  CellNative version, what you saw, and the log from the phone app (game page > Share log). If the
  converter failed, attach its log instead.
- **Code:** keep changes focused, and explain what a change fixes and how you tested it. Changes to the
  ps3recomp runtime go into `patches/0*.patch`, applied in order on the pinned commit (`0001` is
  `git diff <pinned commit>..HEAD` from a ps3recomp checkout, later fixes are their own numbered patch); if they are not Android-specific, consider sending them upstream to ps3recomp too.
- **Tests:** phone app changes should keep `tests/android` passing; runtime changes should keep the
  ps3recomp test scripts in `tools/test_*.py` passing.
