#!/bin/bash
# start-ceph.sh: a one-node Ceph with an S3 gateway, inside a quay.io/ceph/ceph container.
# Why: gives s3-client-lab.py a real S3 gateway on real Ceph storage to race against.
# Who: started by s3-client-lab.py. Changes: only its own container. Data is in memory; throwaway keys.
set -e
# With a certificate and its key in /tls.pem, the gateway also answers on 8443 with TLS.
tls=
if [ -e /tls.pem ]; then tls=" ssl_port=8443 ssl_certificate=/tls.pem"; fi
fsid=$(uuidgen)
cat > /etc/ceph/ceph.conf <<CONF
[global]
fsid = $fsid
mon initial members = a
mon host = 127.0.0.1
auth cluster required = none
auth service required = none
auth client required = none
osd pool default size = 1
osd pool default min size = 1
osd pool default pg autoscale mode = off
osd pool default pg num = 8
mon allow pool size one = true
osd crush chooseleaf type = 0
osd objectstore = memstore
memstore device bytes = 2147483648
[client.rgw.a]
rgw frontends = beast port=8000$tls
rgw thread pool size = 128
CONF
mkdir -p /var/lib/ceph/mon/ceph-a /var/lib/ceph/osd/ceph-0 /var/lib/ceph/mgr/ceph-a
monmaptool --create --add a 127.0.0.1 --fsid "$fsid" /tmp/monmap >/dev/null
ceph-mon --mkfs -i a --monmap /tmp/monmap
ceph-mon -i a
ceph-mgr -i a
osd=$(uuidgen)
ceph osd new "$osd" >/dev/null
ceph-osd -i 0 --mkfs --osd-uuid "$osd" >/dev/null 2>&1
ceph-osd -i 0
radosgw-admin user create --uid=test --display-name=test --access-key=testkey --secret-key=testsecret >/dev/null
# A second gateway on the same storage, as behind a load balancer. GATEWAY_KILL_AFTER kills it that
# many seconds after it answers, so that some writes are cut off in the middle.
sed -i 's/^\[client.rgw.a\]/[client.rgw.b]\nrgw frontends = beast port=8001\nrgw thread pool size = 128\n[client.rgw.a]/' /etc/ceph/ceph.conf
(radosgw -n client.rgw.a -f &)
until curl -s -o /dev/null http://localhost:8000/; do sleep 1; done
while true; do
  radosgw -n client.rgw.b -f & second=$!
  if [ -n "$GATEWAY_KILL_AFTER" ]; then
    until curl -s -o /dev/null http://localhost:8001/; do sleep 0.5; done
    until [ -e /tmp/races-running ]; do sleep 0.5; done   # not while the bucket is being created
    sleep "$GATEWAY_KILL_AFTER"; kill -9 "$second"
  fi
  wait "$second" || true
done
