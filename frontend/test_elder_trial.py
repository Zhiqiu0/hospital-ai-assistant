"""只用本机镜像和容器回环地址检验真实 Nginx 规则。执行 python frontend/test_elder_trial.py。"""

import subprocess
from pathlib import Path


def check_routes():
    # 禁止容器联网和映射端口。一次性证书只在进程内传递，不读本机或生产证书。
    docker = ["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint"]
    cert = subprocess.run(
        [*docker, "openssl", "python:3.12-slim", "req", "-x509", "-newkey", "rsa:2048",
         "-nodes", "-days", "1", "-subj", "/CN=elder.mediscribe.cn",
         "-addext", "subjectAltName=DNS:elder.mediscribe.cn",
         "-keyout", "/dev/stdout", "-out", "/dev/stdout"],
        capture_output=True, check=True, timeout=30,
    ).stdout.decode("ascii")
    config = Path(__file__).with_name("nginx.conf").read_text(encoding="utf-8")
    # 与医院 CI 一样先检查整份配置。仅在测试进程内将养老院上游换成回显服务器。
    script = f"""set -eu
cat >/tmp/ci.pem <<'CERT'
{cert}
CERT
cat >/etc/nginx/conf.d/default.conf <<'CONFIG'
{config}
CONFIG
""" + CHECKS
    subprocess.run([*docker, "sh", "nginx:alpine"], input=script.encode(), check=True, timeout=60)


CHECKS = r"""
for domain in mediscribe.cn paiju.mediscribe.cn anjishiliang.cn elder.mediscribe.cn; do
    d=/etc/letsencrypt/live/$domain
    mkdir -p "$d"
    ln -s /tmp/ci.pem "$d/fullchain.pem"
    ln -s /tmp/ci.pem "$d/privkey.pem"
done
nginx -t
sed -i 's@^error_log .*;@error_log /dev/stderr crit;@; s/^worker_processes .*;/worker_processes 1;/' /etc/nginx/nginx.conf
sed -i 's/172\.17\.0\.1:18628/127.0.0.1:18628/g' /etc/nginx/conf.d/default.conf
cat >/etc/nginx/conf.d/mock.conf <<'MOCK'
server {
    listen 127.0.0.1:18628;
    client_max_body_size 4m;
    access_log off;
    add_header Set-Cookie "session=mock; Path=/trial/; Secure; HttpOnly";
    return 200 "$request_method|$request_uri|$http_host|$http_x_forwarded_proto|$http_cookie|$http_authorization|$http_x_demo|$http_origin";
}
MOCK
nginx
trap 'nginx -s quit' EXIT

# 比对真实上游看到的方法、原始路径、查询串及凭证；失败时只打印用例名和状态。
site=elder.mediscribe.cn
origin=https://$site
source_origin=$origin
request() {
    expected=$1 method=$2 path=$3
    shift 3
    status=$(curl -sS --cacert /tmp/ci.pem --max-time 4 --path-as-is --resolve "$site:443:127.0.0.1" \
        -D /tmp/headers -H "Origin: $source_origin" -H 'Cookie: session=example' -H 'X-Demo: demo' \
        -H 'Authorization: Bearer sample' -X "$method" "$origin$path" \
        -o /tmp/body -w '%{http_code}' "$@") || { echo "$method $path 请求失败"; exit 1; }
    [ "$status" = "$expected" ] || { echo "$method $path: $status != $expected"; exit 1; }
}
forward() {
    request 200 "$1" "$2"
    [ "$(cat /tmp/body)" = "$1|$3|$site|https|$4|$5||$source_origin" ] ||
        { echo "$1 $2 转发路径或请求头错误"; exit 1; }
}

# 小程序仍然只传令牌，去掉 Cookie、演示头和查询串。
for path in /healthz /api/residents; do
    forward GET "$path?ignored=1" "$path" '' 'Bearer sample'
done
for path in /api/wechat /api/residents /api/actions /api/logout; do
    forward POST "$path" "$path" '' 'Bearer sample'
done
# 测试后台按原路径带 Cookie 访问，参数里的编码字符、顺序和重名参数不能改变。
for path in /trial/ /trial/api/me /trial/api/residents /trial/api/export; do
    forward GET "$path" "$path" session=example ''
done
for action in login logout residents actions new import; do
    path="/trial/api/$action?commit=1&x=%2F%26%3F&x=b"
    forward POST "$path" "$path" session=example ''
    if [ "$action" = login ]; then
        grep -iq '^set-cookie: session=mock; Path=/trial/; Secure; HttpOnly' /tmp/headers
    fi
done
# 同源验证在后端执行，代理不能把跨站或缺失的 Origin 改成本站。
source_origin=https://example.invalid forward POST /trial/api/login /trial/api/login session=example ''
source_origin='' forward POST /trial/api/login /trial/api/login session=example ''

# 方法、前缀、路径大小写都需精确匹配。规范化前后路径不一致的请求不能进入任一上游。
for path in / /trial /api/login /api/members /trial/api/members /trial/api/wechat \
    /trial/api/me/ /trial/api/Me /trial//api/me /trial/api/%6de /trial/api%2Fme \
    /trial/other/../api/me /trial/%2e%2e/api/residents /trial/api/%252e%252e/me; do
    request 404 GET "$path"
done
for action in login logout actions new import; do request 404 GET "/trial/api/$action"; done
for path in /trial/ /trial/api/me /trial/api/export /api/login /api/members /trial/api/members; do
    request 404 POST "$path"
done
request 404 HEAD /trial/api/residents --head
for method in PUT DELETE PATCH OPTIONS; do request 404 "$method" /trial/api/residents; done

# 仅导入可到 2 MiB，普通写操作保持原来 64 KiB 的上限。
head -c 65537 /dev/zero >/tmp/data
request 413 POST /trial/api/actions --data-binary @/tmp/data
request 413 POST /api/actions --data-binary @/tmp/data
head -c 2097152 /dev/zero >/tmp/data
request 200 POST /trial/api/import --data-binary @/tmp/data
printf x >>/tmp/data
request 413 POST /trial/api/import --data-binary @/tmp/data

# 同一回环来源短时超过登录限速后，读取接口仍可访问。
for i in 1 2 3 4 5; do request 200 POST /trial/api/login --interface 127.0.0.2; done
request 429 POST /trial/api/login --interface 127.0.0.2
request 200 GET /trial/api/me --interface 127.0.0.2
echo '养老院入口白名单、凭证隔离、路径、请求体限制和独立登录限速通过'
"""


if __name__ == "__main__":
    check_routes()
