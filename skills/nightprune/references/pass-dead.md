# Pass: dead code

Remove code that nothing can reach: unused functions, classes, variables, imports, parameters, exports, unreachable branches, code that was commented out, and files nobody loads.

## For each lead

1. Read the definition and the code around it.
2. Search the whole project for the name, including tests, templates, HTML, JSON, YAML, XML, shell scripts and docs. Search for parts of the name too, since names can be built from strings.
3. Rule out the hidden callers below.
4. Remove it together with what only it used: its imports, helpers, types and constants. Remove its own comment as well.

Leads are guesses from tools. Many are wrong. Work through the surest ones first and stop at the limits of this run.

The leads are not complete. Object keys, methods and names that occur twice are easy to miss, so also look at the export lists and the oldest files yourself.

## Hidden callers

Leave the code if one of these could reach it:

| Where | What calls it without naming it in code |
| --- | --- |
| Web frameworks | Files loaded by path (`page`, `layout`, `route`, `middleware`, `+page`), and their special exports such as `metadata`, `loader`, `generateStaticParams`, `config`, `revalidate` |
| JavaScript | Dynamic `import()`, `require` with a built path, `window.` globals, HTML attributes, component names used as strings, side-effect imports |
| Python | Decorators, `getattr`, entry points in `pyproject.toml`, Django models, admin, signals, management commands, validators such as `clean_FIELD` and `validate_FIELD`, settings files such as `conf.py` that a server or Sphinx reads, `__all__`, pytest fixtures |
| Android, Java, Kotlin | Manifest and layout XML, reflection, dependency injection, Room, serialization, ProGuard keep rules, JNI |
| iOS, Swift | Storyboards, `@objc`, selectors, `Codable` keys, App Intents, widgets, previews, Info.plist |
| Flutter, Dart | Platform channels, `@pragma('vm:entry-point')`, generated `part` files |
| Go, Rust | Interface or trait methods, `init`, build tags, `#[cfg]`, FFI exports, `linkname` |
| Ruby, PHP | `send`, `method_missing`, autoloading by file name, route strings, hooks |
| Everywhere | Cron jobs, CI, Dockerfiles, serverless handlers, webhooks, feature flags, the public API of a published package |

Database columns, stored keys, URL paths, analytics event names and error codes live outside the code. Never remove those as dead.

Something only tests use: list it under `skipped`, because tests stay as they are.
