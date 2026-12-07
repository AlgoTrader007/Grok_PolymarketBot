"""Measure real request latency from this machine to Polymarket's CLOB API.

Read-only: it only calls public GET endpoints. No keys, no .env, no orders.

Usage:
    python clob_latency.py            # 20 samples per test
    python clob_latency.py -n 50      # more samples
"""
import argparse
import http.client
import socket
import ssl
import statistics
import time

HOST = "clob.polymarket.com"
PATH = "/time"  # tiny public endpoint served by the CLOB itself


def ms(seconds):
    return seconds * 1000.0


def fresh_request(ctx):
    """One brand-new connection: DNS + TCP + TLS + first byte."""
    t0 = time.perf_counter()
    addr = socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM)[0][4]
    t_dns = time.perf_counter()
    raw = socket.create_connection(addr[:2], timeout=10)
    t_tcp = time.perf_counter()
    sock = ctx.wrap_socket(raw, server_hostname=HOST)
    t_tls = time.perf_counter()
    req = f"GET {PATH} HTTP/1.1\r\nHost: {HOST}\r\nUser-Agent: polybtc-latency\r\nConnection: close\r\n\r\n"
    sock.sendall(req.encode())
    sock.recv(1)
    t_first = time.perf_counter()
    sock.close()
    return {
        "dns": ms(t_dns - t0),
        "tcp": ms(t_tcp - t_dns),
        "tls": ms(t_tls - t_tcp),
        "first_byte": ms(t_first - t_tls),
        "total": ms(t_first - t0),
    }


def warm_requests(ctx, n):
    """Reused keep-alive connection, like the bot's HTTP session: request -> full response."""
    conn = http.client.HTTPSConnection(HOST, 443, timeout=10, context=ctx)
    conn.request("GET", PATH, headers={"User-Agent": "polybtc-latency"})
    conn.getresponse().read()  # warm up
    out = []
    for _ in range(n):
        t0 = time.perf_counter()
        conn.request("GET", PATH, headers={"User-Agent": "polybtc-latency"})
        resp = conn.getresponse()
        resp.read()
        out.append(ms(time.perf_counter() - t0))
        time.sleep(0.2)
    conn.close()
    return out


def summary(values):
    values = sorted(values)
    p90 = values[min(len(values) - 1, int(round(0.9 * (len(values) - 1))))]
    return f"median {statistics.median(values):7.1f} ms   p90 {p90:7.1f} ms   min {values[0]:7.1f} ms   max {values[-1]:7.1f} ms"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-n", type=int, default=20, help="samples per test (default 20)")
    args = parser.parse_args()
    ctx = ssl.create_default_context()

    print(f"Target: https://{HOST}{PATH}   samples: {args.n}")
    print(f"Local time: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n")

    fresh = []
    for _ in range(args.n):
        try:
            fresh.append(fresh_request(ctx))
        except Exception as exc:
            print("fresh request failed:", repr(exc))
        time.sleep(0.2)
    if fresh:
        print("New connection each time (what a cold order would pay):")
        for key in ("dns", "tcp", "tls", "first_byte", "total"):
            print(f"  {key:<11} {summary([s[key] for s in fresh])}")
        print("  (tcp is mostly the hop to Cloudflare; first_byte includes the trip on to the CLOB in London)\n")

    try:
        warm = warm_requests(ctx, args.n)
        print("Reused connection (what the bot pays per request once connected):")
        print(f"  round_trip  {summary(warm)}")
    except Exception as exc:
        print("warm requests failed:", repr(exc))

    print("\nThe number that matters most is the reused-connection median round trip.")
    print("Run it a few times a day and compare servers with the same command.")


if __name__ == "__main__":
    main()
