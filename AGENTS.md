# GPUDesk release workflow

- Upstream is `https://github.com/Dianana7mi/GPUDesk`. After verifying a requested project update, commit it and push it to GitHub.
- For a Windows application update, build and smoke-test the EXE from the same source commit. Publish it under a new GitHub Release tag and verify the public download and SHA-256.
- Keep local credentials, data directories, logs, and build intermediates out of commits and release assets.
