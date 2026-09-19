# Installation and Deployment

Normal flow:
```text
Source → Build → Publish to distribution directory → HTTP package server → Installer → Validate → Stage → Backup → Install → Activate
```

Agent build:
```bash
./packaging/build-agent.sh
```

Agent installation:
```bash
sudo INFRAGUARD_PACKAGE_URL="http://<package-server>:8000" /tmp/infraguard-agent-0.3.0/installer/install.sh
```

Master build:
```bash
./packaging/build-master.sh
```

Master installation:
```bash
sudo MASTER_PACKAGE_URL="http://<package-server>:8001" /tmp/infraguard-master-0.3.0/installer/install.sh
```

Do not manually copy production files when the installer handles deployment.

Temporary receiver:
```bash
screen -S infraguard-master
cd /usr/local/lib/infraguard-master/master
python3 test_receiver.py
```
Detach with `Ctrl+A,D`.
