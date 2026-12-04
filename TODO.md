# Release follow-up

- Commit the completed working tree in logical steps with the repository's
  configured author. The workspace's Git metadata was read-only during
  implementation, so no commits could be created here.
- Run the macOS and Linux GitHub Actions matrix after publication. The offline
  suite was run locally on Linux. Verify live tmux reattachment and systemd
  activation outside the socket-restricted workspace, and native launchd
  activation on a Mac. Signed-in provider and agent CLI calls were not run.
