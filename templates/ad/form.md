# <Company>: <Role>

## Fields

Every live field, in form order. `*` = required. Source is a `short.md` ID, a `long/` or `why/` file, or `<first name>` (left for the candidate). A long field's Value names the file that holds its text.

| Field | Type | Value | Source |
|---|---|---|---|
| Name* | text | <full name> | `#full-name` |
| Resume* | file | cv/<Name> CV.docx | `cv/cv.md` |
| Cover letter | long | see cover-letter.md | `long/cover-letter.md` |
| <long field>* | long | see answers/<field-slug>.md | `long/<type>.md` |
