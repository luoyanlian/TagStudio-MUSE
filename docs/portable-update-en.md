<!-- SPDX-FileCopyrightText: (c) TagStudio Contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Offline updates for TagStudio-MUSE on Windows

## When your version already uses UserData

1. Close TagStudio-MUSE normally. Wait for library backups, imports, exports and any other writes to finish.
2. Copy the entire `UserData` directory outside the app folder. Keep the previous ZIP or a full copy of the previous app directory.
3. Get the full new ZIP from a trusted source. Verify the ZIP against the published SHA-256 checksum when supplied. Extract the program files over the folder that contains `TagStudio-MUSE.exe` and retain the existing `UserData`.
4. Launch the app. A first launch or a changed build triggers file verification. The app saves `UserData/installed_manifest.json` after successful initialization. Ordinary launches of a verified build check essential files without hashing replaceable dynamic libraries. Keep modified libraries separately. Verify a complete official update before reapplying compatible local changes.

Overlay only the same or a newer version in the same series. Unknown series, damaged receipts, existing libraries without a receipt, mixed series and incompatible data formats stop startup. Keep the receipt and database versions intact. Restore matching pre-update program and data backups in a separate directory. For a legacy version without a receipt, use a copy of that version to export a full data backup, then explicitly restore it in a clean, verified compatible installation. If the version or format is uncertain, retain both copies and stop.

## Future test-to-stable migration

No SR has been published. Only a matching SR source environment can run the offline migration for verified v1.7.4–v1.7.7 test profiles with database 500 and config 1. Never overlay a test build on SR. Use a separate test installation with synthetic data or an isolated compatible copy.

Close the source app, retain the entire old installation as a rollback copy and make an additional offline backup. Extract SR into a new empty directory. Before first launch, run `python -m tagstudio.core.portable_migration "Test app directory" "SR app directory"` from the matching SR source environment. Keep the source unchanged and connected collection drives available. The tool checks both builds, stages a complete verified UserData copy, checks IDs, paths and databases and publishes the copy by rename. On failure, check the source and retry with a clean destination. Roll back with the original test app and its own data, retaining any new work separately.

`UserData` lives beside the executable and contains global preferences, recent libraries, custom assets, independent library data and backups. The ZIP provides program files. When moving the app, take the entire app folder and retain your external collections and original files.

## First migration from an earlier version

The app copies available `settings.toml`, `ui.ini`, icon settings and managed background and icon files from the `config` folder next to the running EXE to `UserData` as needed. It retains the original files and places the migration backup under `UserData/backups/legacy-global-config`. Existing `UserData` settings take precedence. If the portable folder has no valid global settings, first-run personalization opens before any previous library prompt.

If the older version has no usable verification record, the app keeps files it cannot identify. Keep the working old program and its full `config` folder. Extract the new release into a separate, clean folder and copy the old `config` alongside the new executable before launching to check the migration. Use the app to relocate a collection if its path relative to the executable changed.

Leave older `_internal` folders and loose DLLs in the old directory. Use a clean directory for mixed installations, app directories with junctions or failed startup after an overlay. If Windows cannot load the executable because of an old DLL, the program cannot run its own cleanup.

## Recovery

The update archives ordinary files only when the last verified manifest records them, the new build no longer needs them and their SHA-256 still matches. The archive is under `UserData/backups/program-updates`. Modified, locked and unverified files, as well as directory junctions, stay in place. For a verification error, close the app and extract the complete trusted ZIP again. If startup still fails, launch from a clean directory and keep the original directory for diagnosis.

Before restoring user data, close the app and keep a separate copy of the current `UserData`. Restore the full pre-update `UserData` copy with a compatible build. A legacy `config` backup can be used with its corresponding old app. Preserve the old release ZIP or a full app copy if you need to recover replaced executable files or DLLs.
