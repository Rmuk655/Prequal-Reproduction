from pptx import Presentation
from pptx.util import Inches, Pt
P=Presentation(); P.slide_width=Inches(13.33); P.slide_height=Inches(7.5)
def slide(title, bullets=None, img=None, notes=""):
    s=P.slides.add_slide(P.slide_layouts[5]); s.shapes.title.text=title
    s.shapes.title.text_frame.paragraphs[0].font.size=Pt(32)
    if bullets:
        w = Inches(6.2) if img else Inches(12.3)
        tb=s.shapes.add_textbox(Inches(0.5),Inches(1.5),w,Inches(5.6)); tf=tb.text_frame; tf.word_wrap=True
        for i,b in enumerate(bullets):
            p=tf.paragraphs[0] if i==0 else tf.add_paragraph(); p.text="• "+b; p.font.size=Pt(20); p.space_after=Pt(8)
    if img:
        x,y,bw,bh=(Inches(6.9),Inches(1.5),Inches(6.0),Inches(5.6)) if bullets else (Inches(0.5),Inches(1.4),Inches(12.3),Inches(5.8))
        pic=s.shapes.add_picture(img,x,y); k=min(bw/pic.width,bh/pic.height)
        pic.width=int(pic.width*k); pic.height=int(pic.height*k); pic.left=x+(bw-pic.width)//2; pic.top=y
    s.notes_slide.notes_text_frame.text=notes
slide("Prequal: reproduction and study of an NSDI'24 load balancer",
 ["CS3530 Computer Networks project","Paper: Wydrowski, Kleinberg, Rumble, Archer, 'Load is not what you should balance: Introducing Prequal', NSDI 2024","Own C++ implementation of the load balancer, backends, antagonist and metrics","Team: Krishnan R, Hari, and teammates"])
slide("Motivation and problem",
 ["Tail latency in replicated services depends on how requests are spread over servers","Classic policies (round robin, WRR, least loaded, power of two choices) use stale or local load signals","Prequal's idea: use requests-in-flight (RIF) and latency from asynchronous probes","Goal: rebuild the system from scratch and reproduce Figures 6 and 7","New questions the paper does not test: does Prequal hold at small fleets (N=9, 10, 18)? Does it see network delay on a routed path? Does the paper's Linear-rule result (Appendix A) hold?"])
slide("System architecture",img="figures/design/block.png",notes="Work RPCs go only to the chosen server. Probes use separate persistent connections and never block the query path.")
slide("Asynchronous probing",["r_probe = 3 probes per query on average (fractional accumulator)","Targets: random servers without replacement","Idle probing every 100 ms when no queries","Probe timeout 50 ms: only that probe is dropped","Persistent connections, retry with backoff"],img="figures/design/probing.png")
slide("Probe pool and HCL selection",["Pool of at most 16 probes; expire after 1 s; reuse budget; alternate oldest / worst removal","Threshold T = q_rif (0.84) quantile of recent RIF history","Cold = RIF at most T: pick lowest latency","All hot: pick lowest RIF","Fewer than 2 probes: random server"],img="figures/design/hcl.png")
slide("What we built",["Backend with duty-cycled CPU, antagonist thread and RIF/latency tracker","Load balancer with 9 policies: Prequal, WRR, least loaded, LL-Po2C, YARP-Po2C, Linear, C3, random, round robin","Workload generator, metrics, calibration and experiment runner","Unit and integration tests; packet-capture network analysis"])
slide("Result: Figure 6, load ramp",["WRR and Prequal over nine load levels (N=100 shared cores, plus small fleets N=9 and N=10)","Panels: latency, errors per second, backend CPU distribution"],img="figures/fig6-load-ramp-n100-reproduction.png")
slide("Result: Figure 7, selection rules",["All policies at 70% and 90% load","p90 and p99 latency per policy","Repeated at N=100, N=9 and N=10"],img="figures/fig7-selection-rules-n100-reproduction.png")
slide("Sensitivity and network analysis",["Pool size, probe rate, Q_RIF and max probe age swept on the IITH AI server","Packet-capture analysis of probe and work traffic (figures/network-analysis/)","All queue runs finished with exit code 0"])
slide("Beyond the paper",
 ["Small-fleet scaling: Figure 6 and 7 at N=9 and N=10 against the paper's 100 replicas","LL-Po(d)C for d = 1 to 10 and YARP at several probe rates, wider than the paper's d = 2","Stale-information sweep and max-probe-age sweep as separate experiments","Packet-capture analysis of probe and work traffic","Routed deployment in Linux network namespaces with tc netem: Prequal is RTT-blind (half the queries still go to the 20 ms farther backends)","Linear-rule sweep: a lambda=0.5 mix beats RIF-only by 13-25% at N=10 and N=18, unlike the paper's Appendix A","Prequal + RTT: adding the probe RTT cuts mean latency 44-80% on the routed setup"],
 notes="Appendix A Linear sweep reproduced on N=10 (5 slow at 2x, 94% load, 13 lambda values, 3 seeds, calibrated alpha 46-53 ms instead of 75 ms): lambda=0 worst (p99 641 ms), mixes 0.3-0.7 about 320 ms, RIF-only 376 ms, Prequal 330 ms. Prequal beats RIF-only in every seed; the paper's claim that RIF-only beats the mixes is not reproduced at N=10; it also holds with fixed alpha 75 ms, a 150 s phase and an N=18 fleet. Checked against the NSDI'24 paper (main text and Appendix A, fetched from arXiv v1). The paper has no network-loss experiment, no d>2 sweep, no N<100 study and no stale-info or max-age sweep. Appendix A is only the Linear-rule lambda sweep (Figure 10). Probe rate, Q_RIF, pool size 16, error aversion, synchronous mode, the YARP polling match and the Linear rule are in the paper, so they are reproduction, not extension.")
slide("Live demo",["15 s smoke run: 4 backends, antagonist, clients","2 min Prequal run at N=9, then WRR for comparison","Read p99 and errors from summary.csv","Commands: docs/demo-and-extensions.md","Rehearsal (N=9, 90% load, seed 201): Prequal p99 431 ms vs WRR 2711 ms, 0 failures; one run, one seed"])
def netns_slide():
    s=P.slides.add_slide(P.slide_layouts[5]); s.shapes.title.text="Routed deployment: Prequal over an emulated network"
    s.shapes.title.text_frame.paragraphs[0].font.size=Pt(30)
    pic=s.shapes.add_picture("figures/design/netns.png",Inches(0.4),Inches(1.35)); k=min(Inches(6.2)/pic.width,Inches(3.9)/pic.height)
    pic.width=int(pic.width*k); pic.height=int(pic.height*k)
    rows=[("Policy","Requests ok","p99 run 1 / 2 (ms)","Far share"),
          ("Prequal","1977/1977","26.1 / 28.5","0.53"),
          ("Round robin","1977/1977","25.4 / 27.9","0.50"),
          ("RIF-only (Linear, λ=1)","1977/1977","179* / 34.3","0.47")]
    t=s.shapes.add_table(len(rows),4,Inches(6.9),Inches(1.45),Inches(6.0),Inches(2.0)).table
    for c,w in enumerate((2.2,1.3,1.5,1.0)): t.columns[c].width=Inches(w)
    for r,row in enumerate(rows):
        for c,v in enumerate(row):
            cell=t.cell(r,c); cell.text=v; cell.text_frame.paragraphs[0].font.size=Pt(15); cell.text_frame.paragraphs[0].font.bold=(r==0)
    def text(x,y,w,h,lines,size):
        tf=s.shapes.add_textbox(x,y,w,h).text_frame; tf.word_wrap=True
        for i,(b,bold) in enumerate(lines):
            p=tf.paragraphs[0] if i==0 else tf.add_paragraph(); p.text=b; p.font.size=Pt(size); p.font.bold=bold; p.space_after=Pt(6)
    text(Inches(6.9),Inches(3.55),Inches(6.0),Inches(1.6),[
        ("Ping h1 to near / far: RTT 1.3 / 20.9 ms; traceroute: 2 hops via r1; netem drops: 0",False),
        ("deploy/netns_test.sh, 4 backends, 10 s at 200 qps, seed 201, run twice. Far share is from run 1. *179 ms did not repeat (WSL noise). Smoke test at low load, not a result.",False)],13)
    text(Inches(0.4),Inches(5.4),Inches(12.5),Inches(1.9),[
        ("Finding: Prequal is RTT-blind. The probe's latency is the backend's own estimate, so the extra 20 ms network RTT is invisible and about half the queries still go to the far backends.",True),
        ("Our fix, Prequal + RTT (next slide): add the client-measured probe RTT before HCL ranks cold servers.",False)],17)
    s.notes_slide.notes_text_frame.text=("Linux network namespaces, veth pairs and bridges on one host; r1 forwards between three subnets; tc netem sets the per-path delay. "
        "Run 2: Prequal far share 0.50. Probe latency source: load_balancer/include/probe.h:13. Plan and full numbers: docs/extension-routed-deployment.md. "
        "Live demo: sudo bash deploy/netns_test.sh (comes up in about 1 s).")
netns_slide()
slide("Our contribution: Prequal + RTT",
 ["The client already knows when it sent each probe, so it measures the probe's round-trip time and adds it to the backend's reported latency before HCL ranks cold servers",
  "About 10 lines of C++; flag --probe-add-rtt 1, off by default",
  "Far share 0.03-0.13 instead of 0.50 (up to 1200 qps, far 10 ms one way)",
  "Mean latency 44-80% lower than plain Prequal; 47.7 to 9.6 ms at 40 ms far delay",
  "Still spills to far backends when the near ones are hot (far share 0.21 at 1600 qps)",
  "p99 stays near the far RTT: the 7-13% of queries that go far set the tail"],
 img="figures/netns-rtt.png",
 notes="Rootless netns: unshare -rn --fork bash deploy/netns_rtt.sh. 2 near (0.5 ms) + 2 far backends, 20 s runs, 3 seeds, 0 failed requests out of about 1.1 million. Plain Prequal far share 0.49-0.55, same as round robin. Localhost check: no change with the flag on (p50 3.4 vs 3.2 ms). Limits: one WSL host, 4 backends, noisy p99, the RTT includes some client-side scheduling delay. Details: docs/prequal-rtt.md on branch prequal-rtt.")
slide("References",["B. Wydrowski, R. Kleinberg, S. M. Rumble, A. Archer, Load is not what you should balance: Introducing Prequal, NSDI 2024","M. Mitzenmacher, The Power of Two Choices in Randomized Load Balancing, IEEE TPDS 2001","L. Suresh, M. Canini, S. Schmid, A. Feldmann, C3: Cutting Tail Latency in Cloud Data Stores via Adaptive Replica Selection, NSDI 2015","ip-netns(8), Linux manual page: network namespace management (iproute2)","tc-netem(8), Linux manual page: network emulator for delay, loss and rate (iproute2)"])
slide("Backup: likely questions",
 ["Why does RIF-only lose to the lambda=0.5 mix, unlike the paper? We tested three explanations: fixed alpha 75 ms, a 150 s phase, an N=18 fleet. The mix still wins by 13-25%, so none of them explains it; N=100 was not tested for this sweep",
  "Why is N=100 on shared cores? The paper uses 100 replicas but we have about 10 physical cores. The runner packs K = ceil(N / cores) servers per core, each capped at 1/K CPU by a hard quota; the N=9 and N=10 small-fleet runs use dedicated cores as a check",
  "Why is Prequal RTT-blind? The probe reply carries the backend's own latency estimate, measured inside the server, so network delay is never added. A fix is to add the client-measured probe RTT before HCL ranks cold servers",
  "Is the netns run a real network? Yes: separate kernel network stacks, veth links, Linux bridges, a forwarding router and tc netem queues; the same binaries run unchanged over TCP"])
P.save("docs/slides/prequal-presentation.pptx")
