# Offline release replay

The replay lane checks exact Git objects, Flask and MCP health against copies of
a synthetic SQLite database, and the fixed engine's four release paths. The
forge and traffic switches are synthetic. The release claim, source binding,
process fence, stage subprocess, direct Git object admission, and receipt
checks use the integrated release code.

Keep the manifest and bare object store in protected local storage. The runner
reads the manifest from stdin, mounts the source and object store read-only,
and runs with loopback as its only network interface. The output contains case
positions and outcomes, with application data and diagnostic objects confined
to container scratch. No private manifest or captured result belongs in Git.

```sh
REPLAY_IMAGE='<preloaded-replay-image>' \
  sh tests/lightweight_release_replay/run.sh '<integration-tree>' '<bare-object-store>' \
  < '<private-manifest.json>'
```

Use a preloaded Linux image with Python, Git and the historical application's
runtime dependencies. Each `samples` entry supplies the source PR number,
`baseRefOid`, `headRefOid`, the merged commit in `mergeCommit.oid`, the changed
path inventory in `files`, and both CI job identities in
`historical_successful_job_ids`. The runner verifies pinned commits, trees,
ancestry, and the file inventory against the bare object store. The hosted
event and CI responses are rebuilt offline.

The healthy lane settles once. The observation-failure lane restores the
baseline and confirms a single failure comment. The expired-permit and
failed-check lanes refuse admission. This suite provides fixture evidence for
the engine and historical compatibility. Production traffic, real pushes and
the Lucy ledger are outside this replay.
