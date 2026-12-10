# Dashboard Flow Chart

```mermaid
flowchart TD
    OA[Angel One SmartAPI<br/>broker account + market data] -->|REST snapshot + LTP and order websockets| EXP[export_dashboard_data.py<br/>dashboard_exporter]
    EXP -->|every 30s (compose) / on order update| JSON[(logs/dashboard_data.json<br/>logs/wallet_data.json)]

    JSON --> EXPR[Express :4000<br/>/dashboard-stream SSE + file serving]
    JSON --> FLASK[Flask API :5003<br/>api_server.py]

    EXPR -->|SSE snapshots| HOME[Home /dashboard<br/>120s fetch fallback]
    EXPR -->|reads file every 60s| POS[Positions]
    EXPR -->|reads file every 60s| ORD[Orderbook]

    FLASK -->|/api/analytics/*| ANA[Analytics]
    FLASK -->|/api/test-trading| HOME
    FLASK -->|/api/db/logs| LOGS[Logs]
    FLASK -->|/api/instruments CRUD| INS[Instruments page]

    INS -->|save settings| FLASK
    FLASK <--> PG[(PostgreSQL<br/>instruments, trades, daily PnL)]
    PG -->|reads config| DAEMON[strategy_daemon.py]
    DAEMON --> RUN[Strategy runners<br/>core/runner.py + engine]
    RUN -->|orders + market data| OA
    RUN -->|trades, logs, signals| PG

    subgraph Browser [React/Vite frontend :3000]
        HOME
        POS
        ORD
        ANA
        LOGS
        INS
    end
```

Notes:
- The browser never sees the Angel One credentials or broker websocket.
- Pages ignore a snapshot that is not from today and show the Engine as `Unavailable` (see DASHBOARD.md, Data Freshness).
- Test activity (`/api/test-trading`) and the analytics summary cover today only.
- The dashboard is read-only for orders; only Instruments changes config, which the daemon picks up from PostgreSQL.
- Home's `Ready`/`Active` labels are not a daemon health check; use instrument status and daemon logs.
