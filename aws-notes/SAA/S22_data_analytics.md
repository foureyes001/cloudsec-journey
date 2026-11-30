# S22 — Data & Analytics (lectures 243–254)

Exam-only. Answer the exam per the course; current-AWS changes are in the last table.

## 1. Pick-the-service table (most exam questions are this)

| Question says… | Answer |
|---|---|
| Serverless **SQL on files in S3**, ad-hoc, pay per query | **Athena** |
| Query S3 **and** other sources (DynamoDB, RDS, on-prem) with SQL | **Athena Federated Query** |
| **Data warehouse**, analytics (OLAP), complex joins/aggregations, BI | **Redshift** |
| Query S3 data **from Redshift** without loading it | **Redshift Spectrum** |
| **Search** any field, partial/text match, log analytics dashboards | **OpenSearch** |
| **Hadoop / Spark / big data cluster**, migrate on-prem Hadoop | **EMR** |
| **Dashboards / BI** for business users | **QuickSight** |
| Serverless **ETL**, convert CSV → Parquet, data catalog | **Glue** |
| Build a **data lake** fast + **row/column-level** access control | **Lake Formation** |
| Real-time **stream processing** with Flink / SQL on streams | **Managed Service for Apache Flink** |
| Managed **Apache Kafka** | **MSK** |

## 2. Services

### Athena
| Point | Detail |
|---|---|
| What | Serverless SQL on S3 (Presto-based); results saved to S3 |
| Formats | CSV, JSON, ORC, Avro, Parquet |
| Pricing | Per TB of data **scanned** (course: $5/TB) |
| Typical use | Query VPC Flow Logs, ELB logs, CloudTrail logs, BI with QuickSight |
| **Cut cost/speed up** | **Columnar** formats (Parquet/ORC, convert with Glue) · **compress** · **partition** S3 paths (`/year=/month=/day=`) · **bigger files** (>128 MB) |
| Federated Query | **Lambda data source connectors** → DynamoDB, RDS, ElastiCache, CloudWatch Logs, on-prem DBs; results to S3 |

### Redshift
| Point | Detail |
|---|---|
| What | PostgreSQL-based but **OLAP, not OLTP** · columnar · massively parallel |
| vs Athena | Faster joins/aggregations (indexes); you load data in |
| Modes | Provisioned cluster or **Redshift Serverless** |
| Cluster | **Leader node** (plans queries, combines results) + **compute nodes** (run queries); size nodes in advance; Reserved Instances save money |
| Snapshots | Point-in-time, **incremental**, stored in S3 · restore into a **new** cluster · automated every **8 h** or every **5 GB** (or schedule), retention set by you · manual kept until deleted |
| DR | Configure **automatic snapshot copy to another Region** |
| Loading | **Firehose** (lands in S3, then COPY) · **S3 COPY** command (IAM role; via internet or **Enhanced VPC Routing**) · JDBC from EC2 — **insert in large batches** |
| **Spectrum** | Query S3 **without loading**; needs a running cluster; work spread over thousands of Spectrum nodes |

### OpenSearch (formerly Elasticsearch)
| Point | Detail |
|---|---|
| What | Search **any field**, partial matches; usually a **complement** to a database |
| Modes | Managed cluster or **Serverless** |
| SQL | Not native (plugin) |
| Security | Cognito + IAM, KMS at rest, TLS in flight |
| Ingest from | Firehose, IoT, CloudWatch Logs |

**Patterns**
- DynamoDB → **DynamoDB Streams** → Lambda → OpenSearch (search there, then fetch the item from DynamoDB)
- CloudWatch Logs → **subscription filter** → Lambda (real time) or Firehose (near real time) → OpenSearch
- Kinesis Data Streams → Firehose (near real time, can transform with Lambda) or Lambda (real time) → OpenSearch

### EMR (Elastic MapReduce)
| Point | Detail |
|---|---|
| What | Managed **Hadoop** clusters on EC2; ships Spark, HBase, Presto, Flink… |
| Use | Big data processing, ML, web indexing; can be hundreds of EC2 instances; auto-scales (CloudWatch) |
| **Master node** | Manages cluster, health — long-running |
| **Core node** | Runs tasks **and stores data** (HDFS) — long-running |
| **Task node** | Runs tasks only, optional — **good for Spot** |
| Buying | On-Demand (reliable) · Reserved (min 1 yr) · **Spot** (cheap, can lose nodes) |
| Cluster type | Long-running (Reserved) or **transient** (spin up per job) |

### QuickSight
| Point | Detail |
|---|---|
| What | Serverless, ML-powered **BI dashboards**; **per-session** pricing |
| **SPICE** | In-memory engine — only when data is **imported** into QuickSight |
| Enterprise edition | **Column-Level Security (CLS)** |
| Sources | RDS, Aurora, Athena, Redshift, S3, OpenSearch, Timestream, SaaS, on-prem DBs (JDBC), imported files |
| Users/Groups | Exist **inside QuickSight, not IAM** (groups: Enterprise only) |
| Sharing | Build an **analysis** → **publish as dashboard** → share with users/groups (read-only copy) |

### Glue
| Point | Detail |
|---|---|
| What | Serverless **ETL** |
| **Data Catalog** | **Crawlers** scan S3/RDS/DynamoDB/JDBC → table metadata; used by **Athena, Redshift Spectrum, EMR** |
| Parquet conversion | S3 PUT → Lambda/EventBridge → Glue job → Parquet → Athena |
| **Job Bookmarks** | Stop **re-processing old data** |
| DataBrew | Clean/normalise data with pre-built transformations |
| Studio | GUI to build/run ETL jobs |
| Streaming ETL | Spark Structured Streaming; reads **Kinesis Data Streams, Kafka, MSK** |

### Lake Formation
| Point | Detail |
|---|---|
| What | Set up a **data lake in days**; built on top of **Glue** |
| Does | Discover, clean, transform, ingest; blueprints for S3, RDS, relational & NoSQL |
| **Key exam point** | **Fine-grained access control — row and column level**, set **centrally**, enforced for Athena, QuickSight, Redshift, EMR |

### Managed Service for Apache Flink (formerly Kinesis Data Analytics for Flink)
| Point | Detail |
|---|---|
| What | Run Flink apps (Java, Scala, SQL) on streams |
| **Reads from** | **Kinesis Data Streams or MSK** — **NOT Firehose** |
| Features | Provisioned compute, parallel processing, auto-scaling, backups (checkpoints & snapshots) |

### MSK (Managed Streaming for Apache Kafka)
| Point | Detail |
|---|---|
| What | Fully managed Kafka; **alternative to Kinesis** |
| Cluster | Brokers across **up to 3 AZs**; data on **EBS, kept as long as you want** |
| **MSK Serverless** | No capacity management |
| Consumers | Flink, Glue Streaming ETL, **Lambda**, apps on EC2/ECS/EKS |

**Kinesis Data Streams vs MSK**

| | Kinesis Data Streams | MSK |
|---|---|---|
| Message size | **1 MB** (course) | 1 MB default, **configurable higher (e.g. 10 MB)** |
| Scaling unit | **Shards** — split & merge | **Topics/partitions** — can only **add** partitions |
| In-flight encryption | TLS | TLS **or plaintext** |
| At rest | KMS | KMS |

## 3. Big data ingestion pipeline (lecture 254)

IoT devices → **IoT Core** → **Kinesis Data Streams** → **Firehose** (+ Lambda transform; delivers about every 1 min) → **S3 ingestion bucket** → (optional **SQS**) → **Lambda** → **Athena** query → **S3 reporting bucket** → **QuickSight** / **Redshift**

| Why each piece | |
|---|---|
| IoT Core | Collects from devices |
| KDS | Real-time stream |
| Firehose | Batches into S3 (near real time) |
| S3 + Lambda + Athena | Serverless pull-and-query; results land in reporting bucket |
| QuickSight / Redshift | Visualise / warehouse (Redshift is not serverless unless Redshift Serverless) |

## 4. ★ Recall blocks (close the file, rewrite from memory)

★ 4 ways to make Athena cheaper/faster: ____ · ____ · ____ · ____

★ Redshift: OLAP or OLTP? ____ · snapshot DR across Regions = ____ · query S3 without loading = ____

★ EMR node that should NOT be Spot because it stores HDFS data: ____ · node that's ideal for Spot: ____

★ QuickSight in-memory engine: ____ · users live in IAM? ____ · column-level security needs which edition? ____

★ Glue feature that stops re-processing old data: ____ · catalog is used by: ____, ____, ____

★ Row/column-level permissions over a data lake, centrally: ____

★ Flink can read from ____ and ____, but NOT from ____

★ Kafka partitions can be ____ only; Kinesis shards can be ____ and ____

## 5. Current AWS vs course (stale-content lens — answer the exam per the course)

| Course says | Current reality (checked Nov 2026) |
|---|---|
| QuickSight | Became **Amazon Quick Suite** (Oct 2025) with Quick Sight as its BI part; renamed **AWS Quick Sight** (Nov 9, 2026). Features/IAM/`quicksight` ARNs unchanged |
| Kinesis Data Analytics (SQL) | **Discontinued**: no new apps from Oct 15, 2025; apps deleted Jan 27, 2026. Use Managed Service for Apache Flink (or Flink Studio) |
| Kinesis record max 1 MB | Now **up to 10 MiB**, opt-in per stream (Oct 2025) |
| Redshift mostly single-AZ | **Multi-AZ GA for RA3 clusters** (Nov 2023) |
| MSK uses ZooKeeper | **KRaft mode** (no ZooKeeper) supported since 2024; Kafka 4.0 (KRaft only) on MSK since May 2025 |
