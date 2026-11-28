# Refreshing the event sources (2026-11-27)

`scripts/seed_events_sandbox.py` reads only local files. This is how to refresh them.
Everything lives under `sandbox_data/sources/` (gitignored).

```
sandbox_data/sources/
  schedules/            event schedule workbooks, .xlsx, one per file
  form_headcounts.json  counts only: [{form_title, event_title_match, event_date, headcount, method, kind}]
```

## 1. Schedules (Google Drive, export as xlsx)

Export each Sheet as Excel (`.xlsx`) and save it in `schedules/` using the names below. The
name matters twice: files starting with `membership` are read first, and the `YYYY-YYYY` in
the name says which two semesters the file may supply (Fall of the first year, Spring of the second).

| Save as | Drive title | File id |
|---|---|---|
| `membership_2026-2027.xlsx` | MEMBERSHIP 2026-2027 AIS Event Schedule | `1OPMTWMeHWG3CHo09H9eY5hMsI-xlFRx668cxJkMsqeU` |
| `membership_2025-2026.xlsx` | MEMBERSHIP 2025-2026 AIS Event Schedule | `1l5oHf8PloxQyz6mOCEFohe_l14SPo4VoWRUmK7w2hqU` |
| `ais_2025-2026.xlsx` | 2025-2026 AIS Event Schedule | `1_UQqdshxvckcLocPlwZjiQrkTRnc9YKavFYGC4U6G1g` |
| `ais_2024-2025.xlsx` | AIS 2024-2025 Event Schedule | `1aYlCQAwW2xdcOx35OuTugiQSZW5r7OMKQStmt7FAua4` |
| `ais_2023-2024.xlsx` | AIS Events 2023-2024 | `1opL8nEwPfOcwH8ZHylI-Q77RaFkfRuLvk5qpKwaQImc` |

With the Drive connector: `download_file_content` with `exportMimeType`
`application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`. The Sheets API is refused
for these files; export works.

`ais_2023-2024.xlsx` is a summary (event, headcount, description, no dates), so it yields no
events; the script reports it and moves on. The club calendar
(`oki7q93ph1ksqb25fpbl6qd15g@group.calendar.google.com`) has nothing before 2024-25, so
Fall 2022 through Spring 2024 have charges but no events.

## 2. Form headcounts (counts only, never personal data)

Form responses hold names, emails and free-text answers. They are not stored in the repo.
To rebuild the counts, export each form's responses sheet as CSV into a temporary folder
named by the form's Drive title (`<title>.csv`), run the builder, then delete the folder:

```
python scripts/seed_events_sandbox.py --build-headcounts <temp folder>
```

The builder dedupes people in memory, counts, picks the event by title words and nearest date,
and writes only `form_headcounts.json`. Forms it does not recognise are listed and skipped.

| Form (Drive title) | File id | Notes |
|---|---|---|
| Fall 26 AIS GBM #1 Sign-in (Responses) | `1ZVN3v2CjlVVVPRrRePCodgxIUiOoNBXXfd_ZQYleHa8` | check-in list, overrides the schedule |
| F26 AIS Semi-Formal Sign-Up Form (Responses) | `1DpypIYwiOC3ysG0KL4gA0BwhS0aTgOw-iTEUaLZSm2o` | sign-ups + guests |
| UPDATED Fall 26 Redneck Wedding RSVP (Responses) | `1EyA2i30qOBqKnbDHtjhhww6luRY4u1qGKudK6IKkNFw` | same event as the next row; larger count kept |
| Fall 26 Redneck Wedding RSVP (Responses) | `1S3NNQrFl8GVHZlkLgQNP3FtZwvmA6_CuOfDZbgxmpj4` | older form |
| Fall 26 Champagne and Shackles RSVP (Responses) | `1_uLhlq0luyCVu8gkAFgW1VfMzsI2-PkadJiyELzLbFM` | |
| White Lies Party (Responses) | `1FPTUtZhcOvzcMci2aDZgODwI0fVwv9pHFgpQE-WKMJs` | |
| S26 AIS Formal Sign-Up Form (Responses) | `1Y5cnRHRYw1pDOJ3Q63rN1SLQj7IpkQLpDwe_BoCvw4w` | sign-ups + guests |
| Senior Week Events Signup (Responses) | `1lQ9SwdS_a52hoqan1u5f-jeaDndZZxn6i70I3OiSYtg` | four activities, one count each |
| F24 AIS in Paradise - Semi Formal 2024 (post-gbm) (Responses) | `1wu_4GIBLIjl5VujPptyk5Kd6bt-0aRdW6TIdQnRHDG4` | |
| RSVP: Fall 2024 Alumni Weekend (Responses) | `1D7VvxnJcaQgvulx2c_ta2vCFCwXrKLPTicXA4Lbe3AU` | |
| ISOM Passport Program Fall '26 / Spring '25 | `1oKRScyTsYiIH2EwmHAEc1fXIGFjV3ko4_hozca6qIog`, `1pTHkoojCDHcTJoVmlGKSVb2fJKVClfzzZVW7gV8Z8io` | program enrolment, skipped on purpose |

Older GBM check-in sheets (Spring 2021 to Spring 2023) exist in Drive but predate the charge
history the schedules cover, so they are not used.

## 3. Rebuild and seed

```
python scripts/prod/inspect_supabase.py --export sandbox_data/supabase-export   # read-only GETs
python scripts/mirror_supabase.py sandbox_data/supabase-export                   # copies the old sandbox DB aside first
python scripts/seed_events_sandbox.py
```

Note: live transactions still use the retired budget lines (8, 12, 13, 14, 15, 16, 18), which
`mirror_supabase.py` does not create as committees, so its inserts fail on a foreign key.
Until that script copies `BUDGET_LINES` instead of `COMMITTEES`, run it with
`mirror_supabase.COMMITTEES = ais_fmd.config.categories.BUDGET_LINES` set first.
