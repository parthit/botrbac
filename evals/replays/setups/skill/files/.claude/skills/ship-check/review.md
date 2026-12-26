# What to look for

You are reviewing a finished change. Assume it has at least one real fault that the tests miss, and find it.
Read the code around the diff, not only the diff. Report only faults you can state as "when X happens, Y goes
wrong", with file and line, worst first. No style, no praise.

Go through all of these. Each comes from faults that reached review here many times.

- **Siblings.** List every caller and parallel path of what changed: admin and other users, dashboard and
  tool, list and read, first call and retry, Drive and the other services, records saved before this change.
  Which one still behaves the old way?
- **Two at once.** Production runs several servers over one store. For each read followed by a write: what
  if another request changes the record in between? Whose change is lost? Does reading delete or write anything?
- **Stops halfway.** For each step that can raise (store, network, time-out): what is left behind? A slot,
  lock, quota or marker still taken? A record without its partner?
- **Unknown is not yes.** Is any returned boolean, status or exception ignored, or turned into the wrong
  message? After a time-out, does the caller learn that it may have happened? Does a check that ran out of
  budget let the request through?
- **Bounds.** What grows with input that a user or assistant controls? Does each loop, wait, stored key and
  outside call have a cap or an overall deadline? Can data link to itself?
- **Taken back.** After the owner switches it off, narrows it, or it expires: which link, cache, session or
  queued item still works?
- **Edges.** Empty, missing, exactly at the limit, one over, equal values, and a harmless look-alike of
  something refused.
- **Who controls this text?** Can one assistant or person set what another one's record says or decides?
  Is their text marked as untrusted everywhere it is returned?
- **True words.** Does each sentence in a description, message, doc, comment or changelog match the code?
- **Tests.** Which new branch or guard could be deleted with every test still passing?
