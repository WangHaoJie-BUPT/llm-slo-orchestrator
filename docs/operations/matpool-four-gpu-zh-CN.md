# 矩池云四卡实验运行手册

这份手册是部署示例。W6 正式回放使用 AutoDL，采用独立缓存盐、不同的预热窗口和故障时间。实测配置、异步客户端及标定规则见 [W6 四卡报告](../reports/w6-4gpu-l3-benchmark.md)。

## 实验基线

首轮使用一台四卡 Linux 主机、四张同型号 GPU、四个独立 vLLM 副本和一个 Go Router。每个副本使用单卡，`tensor_parallel_size=1`。默认模型名为 `qwen2.5-7b-instruct`，模型权重与 tokenizer 使用同一 revision 的本地快照。Router、vLLM 和压测客户端在同一主机，通过回环地址连接。报告按实际拓扑称为单节点四 GPU 多实例实验。

选机时确认四张卡独占、明确总机价、可 SSH 登录，以及镜像里的 vLLM、PyTorch 和 CUDA 驱动组合能启动模型。把磁盘、关机后的存储计费和模型就绪时间计入预算。先核对结算页总价。已计划的六小时窗口按二十四卡时估算。

## 编译与单卡验收

在实验分支和仓库根目录运行以下命令。`MODEL_DIR` 指向下载或预置的模型快照，`MODEL_REVISION` 填实际的固定提交。`RUN_ROOT` 使用能保留至数据导出的存储目录。记录镜像 ID、模型文件哈希和 GPU 型号。启动脚本会同时记录 vLLM 版本、GPU UUID、完整参数和 Router policy。

```bash
export MODEL_DIR=/path/to/model-snapshot
export MODEL_REVISION=replace-with-real-model-revision
export RUN_ROOT=/path/to/run-artifacts
mkdir -p "$RUN_ROOT"
go build -trimpath -o bin/router ./cmd/router
bin/router --check-config config/cloud-example-policy.yaml
python3 hack/run_replicas.py \
  --out "$RUN_ROOT/single-topology" --gpus 0 \
  --policy config/cloud-example-policy.yaml \
  --served-model qwen2.5-7b-instruct --model-dir "$MODEL_DIR" \
  --model-revision "$MODEL_REVISION"
```

在另一个 SSH 会话通过端口 `8080` 请求 SSE。先用最长输入和输出验证显存余量、模型名、终止事件和输出 usage。对真实短、长请求分别做直接单端点容量试探，然后按 70/30 混合负载测双卡、三卡和四卡参考容量。每轮记录实际注入速率、30 秒左右预热、稳定窗口与清空时间。首轮使用实测的容量比例选择最有区分度的负载点。

## 固定轨迹与测量

下例的 `RATE_RPS` 填标定后选中的速率。以 `mixed`、`prefix`、`priority` 分别生成 A、B、C 的轨迹。使用真实 tokenizer，并保存生成参数。常数和泊松轨迹已支持。突发回放可以使用同样 JSONL 格式，把 `at_s` 换成预先生成的有序突发时间戳。`--ignore-eos` 是本轮统一锁定输出长度时的 vLLM 选项，各组保持一致。

```bash
python3 hack/bench_streaming.py generate \
  --scenario mixed --arrival poisson --rate "$RATE_RPS" --seconds 150 \
  --seed 4201 --tokenizer "$MODEL_DIR" --out "$RUN_ROOT/a-seed-4201.jsonl"
python3 hack/bench_streaming.py replay \
  --trace "$RUN_ROOT/a-seed-4201.jsonl" --seconds 150 --warmup 30 \
  --model qwen2.5-7b-instruct --ignore-eos --out "$RUN_ROOT/a-rr-4201"
```

客户端用发起时刻归属测量窗口，窗口结束后等这些请求完成或超时。TTFT 和 TPOT 来自客户端，TPOT 使用末次生成内容到首个生成内容的间隔除以实际补全 token 数减一。达到两项阈值且完整完成的请求进入 Goodput 和 SLO 达标数。以主机负载、发送滞后、`loadgen_shed` 和缺失 usage 判断样本有效性。每个对照使用相同轨迹，在五个种子上配对和交替顺序。

## 策略矩阵

每组复制 `config/cloud-example-policy.yaml`，修改本组对应字段并保留配置副本。用 `run_replicas.py` 省略 `--gpus` 启动四个副本。基准组固定 `--metrics-interval 2s`。设置 `500ms` 时只变这一项。

| 组别 | 路由设置 | 验证结果 |
| --- | --- | --- |
| A / H1 | `round-robin` 对 `least-outstanding`。额外对照在同一 `slo-prefix-affinity` 评分下切换 `prefillTokenPenaltyMsPerK` | TTFT p95/p99、分端点负载、Goodput |
| H2 | 近饱和时对照 `least-queue` 和 `slo-prefix-affinity`。两组固定准入和关闭亲和 | Goodput、429、尾延迟 |
| B / H3 | 保持 vLLM APC 开启，比较 `least-queue` 与同一 SLO 评分器的亲和开关。`prefixHintTTLSeconds=0` 关闭，候选 TTL 根据预热和复用间隔设定 | vLLM 前缀命中和查询计数增量、TTFT、队列偏斜 |
| C / H4 | 固定评分和流量，只翻转 `lowPriorityAction: accept/reject`。先测混合负载容量，再把目标负载设在约 1.2 倍 | 在线 SLO 达标率和 Goodput、批处理完成率、429 原因 |
| D | 在三卡可承载负载下测试一次四降三。用 `--fault-gpu 0 --fault-after 45 --recover-after 25` 开启进程故障 | 摘除、备用重试、SSE 中断和重新入池时间 |

`prefillTokenPenaltyMsPerK` 默认关闭。用真机预检的数据选择初值，冻结后使用留出的四卡轨迹验证。动态亲和表根据出现实际生成内容的请求更新，缓存命中以 vLLM 计数为准。B 组每轮重启副本建立冷起点，再用同样规则预热。读取每个副本的 `/metrics` 做前后快照，校验实际 vLLM 版本下的缓存指标名称和分母。故障步骤记录的是进程组崩溃和重启。对照同一请求 ID 的客户端记录和 Router 日志，分别验证已经开始的流未重放、响应头前故障触发的备用尝试。

## 归档与停机

记录每轮预热、稳态和排空时长。保留客户端 `client-manifest.json`、`requests.jsonl`、`client-summary.json`，以及 `environment.json`、策略 YAML、健康状态时间线与原始指标。用 Ctrl+C 停止副本监督脚本后会写入末次指标并清理子进程。从本机核对下载后的文件数量与哈希，再结束云端计费。使用仓库的 `manifest.yaml` 和 `summary.json` 约定整理正式证据。策略差值、分优先级达标率和故障切换耗时以实测结果为准。
