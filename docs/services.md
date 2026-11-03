# Local services

Runners detach automatically, so model work continues after the terminal closes. `overseer web` and `overseer watch --notify` are foreground local services; use your normal login manager to keep them running.

On macOS, create a LaunchAgent in your own `~/Library/LaunchAgents` using absolute paths for your checkout and Python. Example template:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>dev.agent-orchestrator.monitor</string>
  <key>ProgramArguments</key><array>
    <string>/ABSOLUTE/PATH/TO/python3</string>
    <string>/ABSOLUTE/PATH/TO/agent-orchestrator/scripts/overseer</string>
    <string>watch</string><string>--notify</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict></plist>
```

Save as `dev.agent-orchestrator.monitor.plist`, validate it with `plutil -lint`, then load it with `launchctl bootstrap gui/$(id -u) PATH_TO_PLIST`. Use a second label and `web --port 4780` arguments for the dashboard. Set `EnvironmentVariables` with PATH if Codex or notification tools require a nonstandard location. Keep the state directory consistent between your login shell and services.

On Linux, run the same commands as user systemd services with `Restart=on-failure` and your installed `overseer` path. The application never installs a system service or changes shell configuration without an explicit local installation step.
