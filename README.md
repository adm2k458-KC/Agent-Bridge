# Agent Bridge 1.0.0-rc.2

Windows candidate source snapshot. Read [the user guide](release/README.md) for first run.
To build and verify from the root with Python 3.12+ on Windows, run

~~~bat
python -B release/build_release.py --output-dir dist
python -B release/verify_release.py --zip dist/AgentBridge-1.0.0-rc.2.zip
~~~

Add --offline-python followed by the path of a Python environment with requirements.txt installed
to exercise the Windows console launchers. Use the same Python and zlib versions to compare ZIP bytes.
This snapshot excludes private settings, operational history, archived tests, and development environments.
