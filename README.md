# LOGIC — Autonomous Desktop AI Companion & Agentic Ecosystem

A private, self-hosted AI companion and automation runtime designed for local OS control, proactive monitoring, memory-augmented reasoning, and asynchronous multi-agent coordination.

---

## Architecture Overview

LOGIC acts as an autonomous operational shell connecting local and cloud LLMs with native Windows controls, hardware telemetry, and messaging networks.

```text
                  +-----------------------------------+
                  |            USER / VOICE           |
                  +-----------------+-----------------+
                                    |
                                    v
                          +-------------------+
                          |     LOGIC Core    | <---> Activity Monitor
                          |    (logic.py)     | <---> SQLite + FTS5 Memory
                          +---------+---------+
                                    |
          +-------------------------+-------------------------+
          |                         |                         |
          v                         v                         v
+-------------------+     +-------------------+     +-------------------+
|   9Router Gateway |     |   Multi-Agent     |     |   Tool Engine     |
| (Multi-LLM Stream)|     |   (Vinci / Sage)  |     | (logic_tools &    |
|                   |     |   via Logic Hall  |     |  logic_skills)    |
+-------------------+     +-------------------+     +-------------------+
```

---

## Key Subsystems

### 1. Unified Gateway & Model Routing
- **9Router Lifecycle Management**: Auto-spawns and monitors local/cloud LLM routing for seamless model switching.
- **Hot-Swapping**: Switch models on the fly without dropping conversation context.

### 2. Memory System (Active)
- **SQLite + FTS5**: Fast, persistent long-term memory with full-text search and contextual auto-recall.
- **Session Summaries**: Automatically compacts and saves conversation history for continuity across restarts.

### 3. Multi-Agent Coordination (`logic_hall.py`)
- **Vinci & Sage**: Asynchronous background worker agents for parallel research, coding, and execution.
- **Non-Blocking Dispatch**: Delegate independent subtasks while keeping the main companion responsive.

### 4. Proactive Heartbeat & Telemetry (`logic_heartbeat.py`)
- **Activity & Schedule Tracking**: Monitors active windows, upcoming calendar events, and system health.
- **Personal News & Notifications**: Aggregates local/global news, Gmail, and phone notifications.

### 5. Tool & Skill Engine
- **`logic_tools/`**: Native automation scripts for web research (`search_net.py`), Messenger, Google Calendar/Drive, ADB phone control, and file management.
- **`logic_skills/`**: Modular procedural playbooks for specialized workflows.

---

## Project Structure

```text
logic/
├── logic.py                     # Core runtime, TTS/voice loop, and command parser
├── logic_hall.py                # Multi-agent coordinator (Vinci & Sage)
├── logic_heartbeat.py           # Proactive background monitoring & telemetry
├── logic_prompt.py              # System prompt & persona builder
├── search_net.py                # Parallel web research & scraping engine
├── personal_news.py             # Location-aware news aggregator
├── logic_tools/                 # Automation scripts & API clients
│   ├── google_calendar_drive_oauth.json
│   ├── send_message_to_messenger.py
│   ├── read_messenger_unread_messages.py
│   ├── scrape_site.py
│   └── ...
├── logic_skills/                # Task-specific procedural playbooks
└── memory/                      # Context summaries & SQLite FTS5 database
```

---

## Terminal Commands & Shortcuts

| Command | Action |
| :--- | :--- |
| `/kill` | Instantly terminates the actively running generated Python script |
| `/v` | Toggle voice input mode on/off |
| `/compact` | Compacts conversational history via summarizer |
| `/save` | Forces an immediate conversation session summary save |
| `/hall` | Inspects status and unread buffers of Vinci and Sage |
| `/stop <vinci/sage/both>` | Sends an emergency stop signal to background workers |
| `/chat off` | Disconnects the active Messenger chat monitoring loop |
| `/overlay` | Toggles the visual speech overlay HUD |
| `/debug` | Toggles prompt debugging output |
| `/model <name>` | Hot-swaps the underlying LLM provider/model |
| `/reload` | Restarts LOGIC cleanly while preserving recent conversation context |

---

## Installation

Run the following command in a **Terminal as Administrator**:

```powershell
iex (irm https://raw.githubusercontent.com/Ancientduck/logic-harness/main/install.ps1)
```

---

## Security & Usage Notice

> *To err is human; to hallucinate with absolute confidence is AI. Keep that in mind.*
