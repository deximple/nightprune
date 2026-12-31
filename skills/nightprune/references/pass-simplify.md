# Pass: simplify

Make a few places shorter and easier to read while every input keeps its result. Pick the files with the most to gain: long functions, copies of the same block, deep nesting. A handful of clear wins beats many small edits.

## Worth doing

- Merge copies of the same logic into one that already exists in the project.
- Replace hand-written code with a standard library call that behaves the same.
- Remove a wrapper, option or abstraction that has one caller and adds nothing.
- Return early instead of nesting; drop conditions that are always true or always false.
- Delete comments that repeat the code.
- Remove wasted work: the same value computed twice, a query or file read inside a loop that could happen once, an import of a whole library for one function that the project already has.

## Leave alone

- Public names, function signatures that other files use, stored data formats, API responses, user-visible text, log and event names.
- Error handling, retries, timeouts, locks, permission checks, input validation, and any odd-looking code with a comment that explains it.
- The order of awaits, effects and writes, unless you can show that nothing depends on it.
- Style that is only a matter of taste. Do not reformat, rename or reorder.

Do not claim a speedup in `why`. Say what work no longer happens.
