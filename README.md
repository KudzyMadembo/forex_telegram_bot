# Forex Telegram Bot

A Python automation pipeline that listens to Telegram trade messages, parses them into structured signals, and executes trades on MetaTrader 5.

## Pipeline

- `Step1_preflight.py`: validates environment and broker/symbol setup
- `step2_listener.py`: listens for new Telegram messages and stores raw payloads
- `step3_parser.py`: parses raw messages into structured trade signals
- `step4_execute.py`: validates and executes trades using MT5
- `pipeline.py`: runs the full end-to-end workflow

## Quick Start

1. Create and activate a virtual environment.
2. Install dependencies:
   - `python-dotenv`
   - `telethon`
   - `MetaTrader5`
3. Copy `.env.example` to `.env` and fill in your own credentials.
4. Run:

```bash
python pipeline.py
```

## Security Notes

- Never commit `.env`, session files, logs, or runtime data.
- Keep API/MT5 credentials private.
- Start with `DRY_RUN=1` when testing.

## License

MIT
