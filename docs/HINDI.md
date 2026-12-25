# Hindi pages (optional reader)

The local OCR reads Latin script only. Pages in Hindi, handwritten or printed, can go to an optional second reader: Sarvam
Document AI, an external service. **It is off by default.**

**Status:** run against the real service on 25 Dec 2026 with three made-up, computer-printed Hindi pages, one of them tilted,
blurred and grainy like a phone photo, and one computer-generated image of a Hindi note on ruled paper. Every line came back
exactly right, in about 3 s per page where timed.

**Real handwriting: one page so far.** A photo of a handwritten Hindi diary page, scored against a transcription made by the
AI coding assistant before it saw the service's answer (not checked by a Hindi reader): **121 of 129 words exactly right (94%)**, 123 (95%) when spelling variants of the same word are
accepted, in 2.8 s. Most of the mistakes were in names and rare words (कांकिलदेव read as कांकिदेव), and one crossed-out word was read
as text. So names on a handwritten page need an officer's eye. One neat page that is not a medical document says little about a
doctor's prescription, which has not been measured. The sample claims pack holds no Hindi pages. The automated tests use a local
stand-in, not the real service.

## What happens to a page

1. Every page goes through the local OCR first.
2. A page counts as unread when two or more lines come back under 80% confidence, or when it has ink but no text. Lines the OCR
   found but could not read at all count too: the handwritten page above had 13 of them and only one weak line. Among the
   sample-pack pages, English handwriting and phone photos included, no page has more than one such line; the Hindi pages tried
   had two or more.
3. **Reader off:** the officer sees a note that the page could not be read. Nothing is sent anywhere.
4. **Reader on:** only that page's image is sent, as `page.jpg`, without the claim id or the file name. The audit log records
   it first (`page_sent_to_hindi_reader`). The page image itself can of course hold personal and health data.
5. The officer sees the text, the labelled fields (नाम, दिनांक, आयु, निदान) and a link to each spot on the page. The claim chat
   can search it, in Hindi. The service often returns a whole page as one block, so the link uses the line positions found by the
   local OCR. When the two do not find the same number of lines, it highlights the whole block instead of guessing.

**The reading never changes a decision.** It is not an input to the fraud checks, the rules or the amount. If the reader is
down, out of credit or slow (60 s limit per page), the page is reported as unread and the claim goes on.

One related fix applies with the reader off too: scraps the local OCR made of a Hindi name (for example "3") no longer raise a
false `name_age_mismatch`. A clearly read, different name still does.

## Turn it on

1. Create an account at Sarvam and an API key.
2. In the account settings, opt out of training on your content (see below).
3. Set in `.env` (or `/etc/starr-copilot.env` on the VM) and restart:

```
HINDI_READER=sarvam
SARVAM_API_KEY=<your key>
```

`GET /healthz` then shows `"hindi": "sarvam"`. To try a key on one document first (this sends every page of it):

```bash
SARVAM_API_KEY=... python -m copilot.hindi page.jpg
```

Cost: INR 0.50 per page before GST when checked on 24 Dec 2026, added to the claim's cost. A page is read once and then cached. At most
`HINDI_MAX_PAGES` (5) pages are sent per claim. On an open demo anyone who can upload can use up the credit.

## Before using it with real claims

This breaks the "no page image leaves the deployment" default, so Starr should approve it first. What Sarvam's public pages say
(24 Dec 2026):

| Question | What is published |
|---|---|
| Where is data processed? | The [trust center](https://www.sarvam.ai/trust-center) says in India for Indian customers. The [privacy policy](https://www.sarvam.ai/privacy-policy) says data may also be processed abroad. The Document AI docs do not say |
| How long is it kept? | 45 days by default ([data retention](https://docs.sarvam.ai/doc-ai/resources/data-retention.md)); other pages say 8 or 30 days. Enterprise contracts can set zero |
| Is it used for training? | By default yes, unless you opt out (privacy policy) |

For production, get India-only processing, zero retention and no training in a contract, or host a Devanagari model inside the
deployment behind the same interface (`HindiReader` in `copilot/hindi.py`).
