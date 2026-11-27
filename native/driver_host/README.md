# AIMSOrbitDriverHost

Small native Windows service controller for `AimsOrbitMonitor.sys`.

Commands: `install <sys>`, `start`, `stop`, `status`, `remove`.

Uses the documented Windows Service Control Manager driver-service APIs. It has no vulnerable-driver mapper, manual kernel PE mapper, trace cleanup, process hiding or anti-cheat manipulation.
