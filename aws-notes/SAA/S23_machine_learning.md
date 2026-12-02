# S23 — Machine Learning (lectures 255–266)

Exam-only. On SAA these are "pick the service from one keyword" questions. Answer per the course; current-AWS changes are in the last table.

## 1. Pick-the-service table

| Question says… | Answer |
|---|---|
| Objects, people, faces, scenes, celebrities in **images/video** · **content moderation** | **Rekognition** |
| **Speech → text** (audio, calls, subtitles) | **Transcribe** |
| **Text → speech** (lifelike voice) | **Polly** |
| **Language A → language B** | **Translate** |
| **Chatbot / voice bot**, understand intent (Alexa tech) | **Lex** |
| **Cloud call centre** / contact flows | **Connect** |
| **NLP on text**: sentiment, key phrases, entities, topics | **Comprehend** |
| NLP on **clinical/medical** text, find **PHI** | **Comprehend Medical** |
| **Build, train, deploy your own ML model** | **SageMaker AI** |
| **ML-powered document search**, natural-language questions over docs | **Kendra** |
| **Real-time product/content recommendations** (amazon.com tech) | **Personalize** |
| Extract **text, handwriting, forms, tables** from scanned docs/PDFs | **Textract** |

## 2. Services

### Rekognition
| Point | Detail |
|---|---|
| What | Find objects, people, text, scenes in **images and videos** |
| Faces | Facial analysis (age range, emotions…) · face search & verification · own face database · celebrity recognition |
| Other uses | Labelling, text detection in scenes, pathing (e.g. sports analysis) |
| **Content Moderation** | Detect inappropriate/offensive content · set a **minimum confidence threshold** · send unsure cases to **Amazon Augmented AI (A2I)** for **human review** |

### Transcribe
| Point | Detail |
|---|---|
| What | Speech → text (automatic speech recognition) |
| **Redaction** | Automatically **removes PII** from transcripts |
| **Automatic Language Identification** | Handles multi-language audio |
| Uses | Customer-service call transcripts · closed captions/subtitles · searchable media metadata |

### Polly
| Point | Detail |
|---|---|
| What | Text → lifelike speech |
| **Pronunciation lexicons** | Custom pronunciation: `St3ph4ne` → "Stephane", `AWS` → "Amazon Web Services" |
| **SSML** (Speech Synthesis Markup Language) | Emphasis, phonetic pronunciation, breathing, **whispering**, Newscaster style |

### Translate
| Point | Detail |
|---|---|
| What | Natural language translation |
| Uses | **Localise** websites/apps for international users; translate large volumes |

### Lex + Connect
| Point | Detail |
|---|---|
| **Lex** | Same tech as Alexa · speech recognition + **natural language understanding (intent)** · chatbots, call-centre bots |
| **Connect** | Cloud **virtual contact centre** · receive calls, build **contact flows** · integrates with CRM/AWS · no upfront cost |
| Typical flow | Phone call → **Connect** → **Lex** (finds intent) → **Lambda** → CRM (e.g. book an appointment) |

### Comprehend
| Point | Detail |
|---|---|
| What | Fully managed, serverless **NLP** |
| Finds | Language · key phrases · people/places/brands/events · **sentiment** · tokens & parts of speech · organises documents **by topic** |
| Uses | Analyse customer emails for what drives good/bad experiences · group articles by topic |

### Comprehend Medical
| Point | Detail |
|---|---|
| What | NLP for **unstructured clinical text**: doctor's notes, discharge summaries, test results, case notes |
| **PHI** | Detects protected health information (**DetectPHI** API) |
| Inputs | Docs in **S3** · real-time via **Kinesis Data Firehose** · audio → **Transcribe** → text → Comprehend Medical |

### SageMaker AI
| Point | Detail |
|---|---|
| What | Fully managed service for **developers / data scientists** to build ML models |
| Covers | Label data → build → **train & tune** → **deploy** — all in one place, no servers to manage |

### Kendra
| Point | Detail |
|---|---|
| What | Fully managed **document search** powered by ML |
| Sources | Text, PDF, HTML, PowerPoint, Word, FAQs… → indexed into a knowledge index |
| Key features | **Natural-language** questions ("Where is the IT support desk?") · extracts answers from inside documents · **incremental learning** from user feedback · manual tuning (importance, freshness…) |

### Personalize
| Point | Detail |
|---|---|
| What | Fully managed ML for **real-time personalised recommendations**; same tech as amazon.com |
| Data in | **S3** (bulk) or real-time via the **Personalize API** |
| Out | Websites, apps, SMS, email · ready **in days, not months** (no ML expertise needed) |
| Uses | Retail product recommendations, media/entertainment, re-targeting |

### Textract
| Point | Detail |
|---|---|
| What | Extract **text, handwriting and data** from scanned documents (PDFs, images) |
| Strength | **Forms and tables** (keeps structure) |
| Uses | Finance (invoices, reports) · healthcare (medical records, insurance claims) · public sector (tax forms, ID documents, passports) |

## 3. Easy-to-mix-up pairs

| Pair | How to tell |
|---|---|
| **Transcribe vs Polly** | Transcribe = audio **in** → text · Polly = text → audio **out** |
| **Transcribe vs Translate** | Transcribe changes **form** (speech → text) · Translate changes **language** |
| **Lex vs Polly** | Lex **understands** what the user wants (intent) · Polly only **speaks** |
| **Comprehend vs Kendra** | Comprehend **analyses** text (sentiment, entities) · Kendra **searches** documents and returns answers |
| **Textract vs Rekognition** | Textract = **documents** (forms, tables, handwriting) · Rekognition = **scenes/faces** (text in a photo) |
| **Comprehend vs Comprehend Medical** | "clinical", "PHI", "patient" → **Medical** |
| **Personalize vs SageMaker AI** | Recommendations with no ML skill → Personalize · build your own model → SageMaker AI |

## 4. ★ Recall blocks (close the file, rewrite from memory)

★ Human review of low-confidence moderation results: ____

★ Transcribe feature that hides personal data: ____ · for mixed-language audio: ____

★ Polly: custom pronunciation = ____ · whispering/emphasis = ____

★ Call → ____ → ____ (intent) → ____ → CRM

★ Clinical text, find PHI: ____ (API: ____)

★ "Ask questions in plain English over company documents": ____

★ Forms and tables from scanned invoices: ____

★ Real-time recommendations, amazon.com tech: ____ · data comes from ____ or ____

## 5. Current AWS vs course (stale-content lens — answer the exam per the course)

| Course says | Current reality (checked Dec 2026) |
|---|---|
| SageMaker | Renamed **SageMaker AI** (Dec 2024); the name "Amazon SageMaker" now means the wider data + AI platform (SageMaker Unified Studio) |
| Comprehend topic modeling / event detection | **Closed to new customers**; AWS suggests Bedrock LLMs instead. Other Comprehend features unaffected |
| Rekognition video (incl. streaming) | **Streaming Video** and **Bulk Image Analysis** closed to new customers from **Apr 30, 2026**; people pathing discontinued (per AWS blog). Image APIs unaffected |
