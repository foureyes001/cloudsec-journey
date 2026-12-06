# S24 — Monitoring & Audit: CloudWatch, CloudTrail, Config (lectures 267–284)

Exam-only. High-yield section for SAA **and** for cloud security later. Answer per the course; current-AWS changes are in the last table.

## 1. The big three (lecture 284 — learn this table cold)

| Service | Answers the question | Example (an ELB) |
|---|---|---|
| **CloudWatch** | **How is it performing?** Metrics, logs, alarms, dashboards | Incoming connections, error codes as % over time |
| **CloudTrail** | **Who did what, when?** Records **API calls** in the account | Who changed the ELB settings |
| **Config** | **What did it look like, and is it compliant?** Config history + rules | Security group rules of the ELB over time; does it have an SSL cert attached? |

## 2. Pick-the-feature table

| Question says… | Answer |
|---|---|
| EC2 **memory/RAM**, disk space, processes not in metrics | **CloudWatch (Unified) Agent** — not pushed by default |
| Alert when a metric crosses a threshold | **CloudWatch Alarm** |
| Reboot/recover an EC2 automatically on failed status check | Alarm → **EC2 Instance Recovery** |
| Combine several alarms (reduce noise) | **Composite alarm** (AND / OR) |
| Count "ERROR" lines in logs → alarm | **Metric filter** → metric → alarm |
| Search/analyse logs with a query language | **CloudWatch Logs Insights** |
| Watch logs **live** while debugging | **Logs Live Tail** |
| Send logs **in real time** to another service / account | **Subscription filter** |
| Logs to S3 (not real-time) | **CreateExportTask** (can take up to 12 h) |
| Run something on a **schedule** (cron) or **react to an event** | **EventBridge** |
| React to a specific **API call** (e.g. DeleteTable) | **CloudTrail → EventBridge → SNS/Lambda** |
| Top-N "who is causing it" (top talkers, worst hosts) | **Contributor Insights** |
| Metrics for ECS/EKS/Fargate containers | **Container Insights** |
| Lambda performance details (cold starts, memory) | **Lambda Insights** |
| Auto dashboards for app problems | **Application Insights** |
| Network health AWS ↔ **on-prem** (Direct Connect / VPN) | **Network Synthetic Monitor** |
| Who deleted the EC2 instance? | **CloudTrail** |
| Unusual burst of API activity | **CloudTrail Insights** |
| Are all S3 buckets non-public / is SSH open? | **Config rules** |
| Auto-fix non-compliant resources | **Config remediation** (SSM Automation documents) |

## 3. CloudWatch

### Metrics
| Point | Detail |
|---|---|
| Basics | Metric belongs to a **namespace**; has **dimensions** (up to 30), e.g. instance id; timestamps |
| EC2 | Default every **5 min**; **detailed monitoring** = every **1 min** (paid) |
| Custom metrics | Push your own (e.g. RAM) |
| Dashboards | Combine metrics |

### Logs
| Point | Detail |
|---|---|
| Structure | **Log groups** (often = an app) → **log streams** (instance / file / container) |
| Retention | Set per group: from 1 day up to 10 years, or never expire |
| Encryption | **By default**; can use your own **KMS** key |
| Sources | SDK, CloudWatch agents, Beanstalk, ECS, **Lambda**, **VPC Flow Logs**, **API Gateway**, **CloudTrail** (filtered), **Route 53** (DNS queries) |
| **Metric filters** | Turn log patterns into metrics → alarms. **Don't apply to old data**, only data after creation |
| **Logs Insights** | Query language, visualise, query **many log groups and accounts**; **not real-time** (historical queries) |
| **Export to S3** | **CreateExportTask** — up to **12 h** to be available; **not near real-time** |
| **Subscription filters** | **Real-time** stream to **Kinesis Data Streams, Firehose, Lambda** (OpenSearch via those) |
| Cross-account / multi-region | Subscription filter → **destination** in the other account (with access policy + IAM role) → Kinesis → Firehose → S3 |
| **Live Tail** | Real-time view of incoming log events in the console, for debugging |

### Agents
| Point | Detail |
|---|---|
| Why | EC2 sends **no logs** and **no RAM metrics** by default |
| **Unified Agent** (use this one) | Logs **plus** system metrics: **RAM, processes (procstat), disk space, swap, netstat**; config can be stored in **SSM Parameter Store** |
| Old Logs agent | Logs only |
| Needs | An **IAM role** with permission to send |
| Also on-prem | Yes — works on on-prem servers too |

### Alarms
| Point | Detail |
|---|---|
| States | **OK · INSUFFICIENT_DATA · ALARM** |
| Period | Seconds the metric is evaluated over; **high-resolution custom metrics: 10 s / 30 s** |
| Targets | **EC2 action** (stop, terminate, reboot, **recover**) · **Auto Scaling** action · **SNS** (→ anything) |
| **Composite alarms** | Watch other alarms' states, AND/OR; cut alarm noise |
| **EC2 Instance Recovery** | On status-check failure (instance / system / attached EBS): keeps **same private IP, public IP, Elastic IP, metadata, placement group** |
| From logs | Metric filter → alarm |
| **Test an alarm** | CLI `set-alarm-state` |

### Network Synthetic Monitor
| Point | Detail |
|---|---|
| What | Monitors network between **AWS-hosted app** and **on-prem** over **Direct Connect or VPN** |
| How | **No agent**; reports **packet loss** and **latency** to CloudWatch |

### Insights (lecture 278)
| Feature | For |
|---|---|
| **Container Insights** | ECS, EKS, Kubernetes on EC2, **Fargate** |
| **Lambda Insights** | Lambda (system-level metrics via a Lambda **layer**) |
| **Contributor Insights** | **Top-N contributors**: worst hosts, heaviest network users, URLs with most errors (e.g. from VPC Flow Logs) |
| **Application Insights** | **Automated dashboards** for problems in apps (Java, .NET, IIS, SQL Server…) |

## 4. EventBridge (formerly CloudWatch Events)

| Point | Detail |
|---|---|
| Triggers | **Schedule (cron)** e.g. run Lambda every hour · **Event pattern** e.g. "IAM root user sign-in" → SNS |
| Targets | Lambda, SQS, SNS, Step Functions, Kinesis, ECS task, CodePipeline… |
| **Event buses** | **Default** (AWS services) · **Partner** (SaaS: Zendesk, Datadog…) · **Custom** (your apps) |
| Archive & replay | Archive events (all/filtered, forever or set period) and **replay** them |
| **Schema Registry** | Infers event structure; generates code for your app |
| **Resource-based policy** | Allow other accounts/Regions to send events → **central event bus for the whole Organization** |

## 5. CloudTrail

| Point | Detail |
|---|---|
| What | Records **API calls** (console, SDK, CLI, AWS services) → **governance, compliance, audit** |
| Default | **Enabled by default**; **Event history kept 90 days** |
| Longer | Send trail to **S3** (analyse with **Athena**) and/or **CloudWatch Logs** |
| Scope | Trail can apply to **all Regions** (default) or one |
| **Management events** | Changes to resources (e.g. create subnet, attach policy) — **logged by default**; split read/write |
| **Data events** | E.g. **S3 object-level** (GetObject, PutObject), **Lambda invoke** — **NOT logged by default** (high volume) |
| **CloudTrail Insights** | Detects **unusual write activity** (hitting limits, burst of IAM actions, gaps in maintenance) — must be enabled; findings to console, S3, EventBridge |
| **+ EventBridge** | Any API call can trigger an EventBridge rule, e.g. `DeleteTable` in DynamoDB → SNS alert; `AssumeRole`, `AuthorizeSecurityGroupIngress` → alert |

## 6. Config

| Point | Detail |
|---|---|
| What | Records **resource configuration** over time + checks **compliance** |
| Answers | Unrestricted SSH open? Public S3 bucket? How did my ALB config change? |
| Scope | **Per Region** service; can **aggregate across Regions and accounts**; data can go to S3 (query with Athena) |
| **Rules** | **AWS managed** rules or **custom** (Lambda) · evaluate **on change** or **periodically** |
| **Does NOT prevent** | Rules only **flag** non-compliance; they don't deny actions (use IAM/SCPs for that) |
| **Remediation** | **SSM Automation documents** (AWS-managed or custom, which can call Lambda); set **retries** |
| Notifications | **EventBridge** on non-compliance; **SNS** for all config changes/compliance |
| Cost | Per configuration item recorded + per rule evaluation (no free tier) |

## 7. ★ Recall blocks (close the file, rewrite from memory)

★ Performance = ____ · who did what = ____ · what it looked like + compliant? = ____

★ RAM on EC2 needs ____; its config can live in ____

★ Logs to S3 in real time? Use ____, not ____ (which can take up to ____ h)

★ Subscription filter targets: ____, ____, ____

★ Metric filters apply to old data? ____

★ Alarm states: ____, ____, ____ · test with ____

★ Instance recovery keeps: ____, ____, ____, ____, ____

★ CloudTrail event history: ____ days · data events logged by default? ____ · detect unusual activity: ____

★ React to `DeleteTable`: ____ → ____ → ____

★ Config rules block actions? ____ · auto-fix with ____

★ Top-N contributors: ____ · AWS ↔ on-prem network monitor: ____

## 8. Current AWS vs course (stale-content lens — answer the exam per the course)

| Course says | Current reality (checked Dec 2026) |
|---|---|
| CloudTrail Lake (if mentioned) | **Closed to new customers from May 31, 2026**; AWS points to CloudWatch instead. Trails, Insights and normal CloudTrail are fully supported |
| Subscription filters → Kinesis, Firehose, Lambda | **OpenSearch** is now also a direct destination; **account-level** subscription filters exist (Jan 2024) |
| Config rules only evaluate deployed resources | **Proactive mode** can evaluate resources **before** deployment (still doesn't block them) |
| Managed rules list | Large expansion (191 added in Jul 2026) — irrelevant for the exam |
