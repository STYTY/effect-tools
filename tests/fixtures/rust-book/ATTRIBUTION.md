# rust-book fixture - attribution

These Markdown files are a **subset** of the Rust Programming Language book:

* repository: <https://github.com/rust-lang/book> (`rust-lang/book`)
* pinned commit: `1500248d8f230566e4ec9f27fcbb8fe9e2898ab1`
* licence: **MIT OR Apache-2.0** (dual-licensed). The upstream `LICENSE-MIT` and
  `LICENSE-APACHE` files apply to these files; neither is vendored here because only
  chapter sources are, so see the repository root for the full licence texts.
* every file below was copied verbatim from the pinned commit and verified by sha256
  against the fetch manifest used for the end-to-end evaluation.

The copies exist so the knowledge-base retrieval/analysis regression tests have real,
licence-clear technical prose (plus Rust code fences) to work on, small enough to keep the
test suite fast. They are used for testing only and are not modified.

Provenance note: the copies come from the pristine fetched tree, not from the 83-chapter
evaluation subset - one file in that subset (`ch04-01-what-is-ownership.md`) was edited by
that evaluation's incremental-sync experiment and no longer matches the pinned commit.
Every file vendored here does match it.

Why each file is here: the first group has one chapter per frozen query; the second group
are chapters that the 83-chapter benchmark actually ranked in a top 5, so retrieval has
something to be wrong about.

| file | bytes | sha256 (first 12) | why |
| --- | --- | --- | --- |
| `ch04-01-what-is-ownership.md` | 25352 | `873724c6862a` | Q7 what happens when a String is moved and used afterwards |
| `ch06-02-match.md` | 12595 | `db9a32dfa0c2` | Q3 pattern match on an Option value with match |
| `ch06-03-if-let.md` | 6634 | `f6fcaea8b33c` | Q9 use if let to handle only one match arm |
| `ch09-02-recoverable-errors-with-result.md` | 26432 | `dab3e88d324c` | Q2 what unwrap does when the Result is an error |
| `ch10-02-traits.md` | 18682 | `705ae11758c6` | Q1 generic function with a trait bound |
| `ch10-03-lifetime-syntax.md` | 30935 | `8660fe043e6c` | Q8 lifetime elision error |
| `ch15-01-box.md` | 13269 | `67822be0c96d` | Q6 store a heap allocated value with Box |
| `ch16-01-threads.md` | 12564 | `84d2e46991bc` | Q10 spawn a new thread and join it |
| `ch16-03-shared-state.md` | 12519 | `9aa8adf23ccf` | Q5 share a value between threads with a Mutex |
| `ch04-02-references-and-borrowing.md` | 10608 | `7d983eec6235` | Q4 dangling reference the borrow checker rejects |
| `ch20-03-advanced-types.md` | 14390 | `640f8f52f31c` | Q1 fts rank 1 |
| `ch13-01-closures.md` | 20936 | `a20cbb0b6af2` | Q7 fts rank 1 |
| `ch19-01-all-the-places-for-patterns.md` | 11039 | `6d7fcf955b94` | Q3 vector rank 1 |
| `ch20-02-advanced-traits.md` | 22062 | `f544ee583a8c` | Q1 noise |
| `ch19-02-refutability.md` | 4380 | `815644eaa089` | Q3/Q9 pattern noise |

Total: 15 files, 242397 bytes.

Upstream repository licence header, for the record: the book states it is available under
the MIT license or the Apache License, Version 2.0, at your option.
