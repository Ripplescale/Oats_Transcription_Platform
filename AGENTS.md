# Oats project instructions

- Before starting a task, give a time estimate and a short plan. For longer work, share progress so the user can steer. Delegate when helpful.
- Plan and implement features for both Windows and macOS. Inspect both platform paths, including setup, runtime and UI, even if the current checkout targets one platform.
- Flag expected platform difficulties, performance limits or missing support to the user **before** implementing a feature. Explain what would differ, and agree on scope before accepting a platform-specific gap.
- Prefer shared behavior and tests. Check each platform, report any untested paths or remaining differences explicitly, and distinguish simulated checks from native runs.
