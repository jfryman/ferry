"""lossy_proxy.py: a TCP proxy in front of an S3 gateway that swallows about half of the answers.

What: passes every request on unchanged, waits until the gateway has answered, then either returns that
      answer or drops the connection. A dropped one is a write that may have happened, unknown to the writer.
Why:  killing a gateway rarely hits the moment between the write and its answer; this always does.
Who:  started by s3-client-lab.py. Usage: lossy_proxy.py <listen port> <gateway port>
Changes: nothing. Only PUTs lose answers, so that the test's own reads work.
"""
import random
import socket
import socketserver
import sys


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.create_connection(("localhost", int(sys.argv[2]))) as gateway:
            request = self.request.recv(65536)
            if not request:
                return
            gateway.sendall(request)
            gateway.settimeout(0.05)
            self.request.settimeout(0.05)
            answer = b""
            while True:  # one exchange per connection is enough: the client opens a new one
                try:
                    more = self.request.recv(65536)
                    if more:
                        gateway.sendall(more)
                except TimeoutError:
                    pass
                try:
                    data = gateway.recv(65536)
                    answer += data
                    if not data:
                        break
                except TimeoutError:
                    if answer.split(b" ", 2)[1:2] == [b"100"]:  # the client waits for this before it sends the body
                        interim, _, answer = answer.partition(b"\r\n\r\n")
                        self.request.sendall(interim + b"\r\n\r\n")
                    if answer:
                        break
            if request.startswith(b"PUT") and random.random() < 0.5:
                return
            self.request.sendall(answer)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256


Server(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
