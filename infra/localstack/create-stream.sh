#!/bin/sh
# Runs inside LocalStack once it is ready (mounted into /etc/localstack/init/ready.d).
#
# The stream is infrastructure, so it is created here rather than by the
# application: an API that creates the resources it writes to would need
# permissions it should never have in a real account, and would hide a missing
# stream instead of reporting it.
#
# LocalStack keeps nothing between restarts, so this runs on every start. The
# consumer notices that the stream is new and discards its old checkpoint.
set -eu

awslocal kinesis create-stream \
    --stream-name "$KINESIS_STREAM_NAME" \
    --shard-count 1
awslocal kinesis wait stream-exists --stream-name "$KINESIS_STREAM_NAME"
echo "Kinesis stream $KINESIS_STREAM_NAME is ready"
