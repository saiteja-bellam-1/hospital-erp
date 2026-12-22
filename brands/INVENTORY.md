# Brand leak inventory

Surfaces that currently carry KT identity and must follow the active brand pack.

## Windows identity

- `backend/hospital_erp.spec` EXE name `KTHEALTHERP`
- `build_exe.bat`, `build_installer.bat`
- `installer/installer.iss` AppName, AppId, install dir, publisher URL, firewall rule
- `backend/launcher.py` shortcut, mutex, startup dialogs
- `backend/assets/icon.ico`, `icon.png`
- Trial paths in `backend/app/services/trial.py`

## Hospital UI

- Default logo `frontend/src/assets/Final Logo KT (1).jpg`
- `frontend/src/contexts/BrandingContext.js`, `HospitalLogo.js`, Login, HomeGrid, Dashboard
- `frontend/public/index.html`, `manifest.json`
- Help, License, Software Update copy
- Bundled intro site `frontend/website/`

## Files hospital staff can open

- Database `kthealth_erp.db` and backup folder names
- Excel / GST / import template titles
- Download names such as `KT HEALTH ERP.url`

## License Manager

- `license-manager/frontend/src/App.js` logo and titles
- `license-manager/backend/app.py` titles, default filenames, embedded keys
- `KTLicenseManager.exe`

## Source internals

- README, CLAUDE, installer README, docs, `.cursor/rules`
- Comments, FastAPI titles, tests that assert `KT HEALTH ERP`

## Trust and updates

- `backend/app/licensing/crypto.py` public key
- `backend/app/services/update_service.py` repo `saiteja-bellam-1/KTH-releases`
- `backend/tools/private_key.pem` and License Manager private key
