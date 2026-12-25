> Для использования на собеседованиях и экзаменах

# AudioFlow

A Windows desktop app that captures spoken questions, recognizes speech in Russian, English, or Latvian, and sends the text to an AI model. Answers can appear in the desktop window or on a second monitor.

AudioFlow supports Gemini, Claude, LM Studio, Ollama, and other OpenAI-compatible local servers.

## Features

- System audio capture through Windows WASAPI loopback
- Microphone fallback
- Russian, English, and Latvian speech recognition
- Gemini, Claude, and local model support
- Project source files added as AI context
- Answer window on a selected monitor
- Global keyboard shortcuts
- Workspace reload without restarting
- Automatic dependency checks
- Self-test mode

## AI Providers

### Gemini

Set `GEMINI_API_KEY` in `.env`:

```env
GEMINI_API_KEY=
GEMINI_MODEL=gemini-flash-latest
GEMINI_FALLBACKS=gemini-flash-lite-latest,gemini-3.5-flash-lite,gemini-3.1-flash-lite
```

Create a Gemini key at [Google AI Studio](https://aistudio.google.com/apikey).

### Claude

Set `ANTHROPIC_API_KEY` in `.env`:

```env
ANTHROPIC_API_KEY=
CLAUDE_MODEL=claude-sonnet-5-5
CLAUDE_MAX_TOKENS=1500
```

### Local Models

AudioFlow can connect to LM Studio, Ollama, or another OpenAI-compatible server:

```env
LOCAL_LLM_URL=
LOCAL_LLM_MODEL=
```

Leave both values empty to detect LM Studio or Ollama automatically and use the first available model. When LM Studio has a loaded model, AudioFlow prefers it.

## Requirements

- Windows
- Python 3.10 or newer
- A microphone or an available audio output device
- Internet access for Google Speech Recognition
- One configured AI provider:
  - Gemini API key
  - Anthropic API key
  - Local LLM server

`PyAudioWPatch` is used for system audio capture on Windows.

## Installation

Clone the repository:

```bash
git clone https://github.com/Tomix13051305/AudioFlow.git
cd AudioFlow
```

Create a virtual environment:

```bash
python -m venv .venv
.venv\Scripts\activate
```

Install the dependencies:

```bash
python -m pip install -r requirements.txt
```

Create the configuration file:

```bash
copy .env.example .env
```

Configure at least one AI provider in `.env`.

## Configuration

### AI Backend

```env
AI_BACKEND=auto
```

Supported values:

- `auto` - Claude if configured, then Gemini, then a local server
- `claude`
- `gemini`
- `local`

### Gemini Settings

```env
GEMINI_HEDGE_DELAY=2.5
GEMINI_TIMEOUT=12
GEMINI_DEADLINE=30
```

After `GEMINI_HEDGE_DELAY` seconds without a response, AudioFlow can start a request to a fallback model. `GEMINI_DEADLINE` limits the total wait time.

### Workspace Context

```env
WORKSPACE_DIR=./workspace
MAX_CONTEXT_CHARS=200000
```

AudioFlow reads source files from `WORKSPACE_DIR` and includes them in the AI prompt. `MAX_CONTEXT_CHARS` sets the maximum context size.

Replace `workspace` with the directory you want AudioFlow to analyze.

The following file types are included:

- `.py`, `.js`, `.jsx`, `.ts`, `.tsx`
- `.java`, `.c`, `.h`, `.cpp`, `.hpp`, `.cs`
- `.go`, `.rs`, `.rb`, `.php`
- `.kt`, `.swift`
- `.html`, `.css`, `.scss`, `.md`
- `.json`, `.yaml`, `.yml`, `.toml`
- `.sh`, `.sql`

These directories are ignored:

- `.git`
- `node_modules`
- `venv`
- `.venv`
- `__pycache__`
- `build`
- `dist`
- `.idea`
- `.vscode`

### Audio Settings

```env
AUDIO_SOURCE=auto
LOOPBACK_DEVICE=
MIN_WORDS=2
SILENCE_SEC=1.2
PHRASE_LIMIT_SEC=30
ENERGY_THRESHOLD=0
```

`AUDIO_SOURCE` supports:

- `auto` - WASAPI loopback first, then microphone
- `loopback` - system audio only
- `mic` - microphone only

Set `LOOPBACK_DEVICE` to part of a Windows output device name if the default output is not the desired source. Leave it empty to use the default output.

Set `ENERGY_THRESHOLD` to a fixed microphone threshold. Use `0` for automatic calibration.

### Display Settings

```env
DISPLAY_FONT_SIZE=28
DISPLAY_SIZE=900x600
DISPLAY_MONITOR=1
```

Monitor `0` is usually the primary monitor. Monitor `1` is usually the second monitor. The answer window remembers its position and size.

## Running

Start the desktop app:

```bash
python audio_flow.py
```

Run without audio or the GUI:

```bash
python audio_flow.py --selftest
```

Run the self-test and make a real AI request:

```bash
python audio_flow.py --selftest --api
```

AudioFlow prevents a second instance from starting.

## Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Ctrl+Shift+Q` | Start or stop listening |
| `Ctrl+Shift+W` | Show or hide the answer window |
| `Ctrl+Shift+E` | Submit the current query immediately |

Global shortcuts require the `keyboard` package. If it is unavailable, the shortcuts work only while the AudioFlow window is focused.

## How It Works

1. AudioFlow opens a WASAPI loopback device or a microphone.
2. It captures phrases and detects their endpoints.
3. Google Speech Recognition converts them to text.
4. Russian, English, and Latvian results are compared before one language is selected.
5. The query is combined with the workspace context.
6. Claude, Gemini, or a local model generates an answer.
7. The answer appears in the desktop interface and can also appear on another monitor.

## Project Structure

```text
AudioFlow/
├── audio_flow.py
├── requirements.txt
├── .env.example
├── .gitignore
└── workspace/
```

## Troubleshooting

### No audio source is available

Install the dependencies again:

```bash
python -m pip install -r requirements.txt
```

For system audio capture, make sure `PyAudioWPatch` is installed. For microphone capture, make sure Windows allows microphone access.

### No AI provider is available

Set `GEMINI_API_KEY` or `ANTHROPIC_API_KEY`, or start a local server through LM Studio, Ollama, or another compatible application.

### The second monitor is not detected

Set `DISPLAY_MONITOR` in `.env`. If Windows monitor information cannot be read, AudioFlow opens the answer window as a normal desktop window.

### Speech recognition is inaccurate

Try changing:

```env
MIN_WORDS=2
SILENCE_SEC=1.2
ENERGY_THRESHOLD=0
LANG_BOOST=lv-LV:1.3
```

`LANG_BOOST` uses `language-code:weight` format. For example, `lv-LV:1.3` gives Latvian a higher preference when recognition confidence is close.

## Privacy

Audio is processed locally until the recognized text is sent to the configured provider. Gemini, Claude, Google Speech Recognition, or your local server may receive the query and workspace context.

Do not include API keys, passwords, private source code, or sensitive files in workspace context unless you accept that this information will reach the selected provider.

## Responsible Use

AudioFlow is a voice-assisted project analysis tool. If you use it during an interview or examination)), follow the rules of the institution or interviewer. Do not use it to bypass permitted testing conditions or academic integrity requirements.

## License

No license is currently declared in this repository. Add a license before distributing or accepting contributions.
