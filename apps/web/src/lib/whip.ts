/**
 * Minimal WHIP (WebRTC-HTTP ingestion) publisher.
 *
 * Non-trickle: the offer is sent after ICE gathering finishes, so a session needs one POST
 * (carrying the single-use publish token) and one DELETE on stop, and no PATCH requests.
 *
 * Not exercised against a real MediaMTX in this repository's tests: only type-checked and
 * built. See docs/ARCHITECTURE.md, "Browser camera".
 */

export interface WhipSession {
  stop: () => Promise<void>;
  /** Fires once when the peer connection fails or closes without `stop` being called. */
  onEnded: (callback: () => void) => void;
}

const ICE_GATHER_TIMEOUT_MS = 4000;

function waitForIce(pc: RTCPeerConnection): Promise<void> {
  if (pc.iceGatheringState === 'complete') return Promise.resolve();
  return new Promise((resolve) => {
    const done = () => {
      pc.removeEventListener('icegatheringstatechange', check);
      window.clearTimeout(timer);
      resolve();
    };
    const check = () => {
      if (pc.iceGatheringState === 'complete') done();
    };
    const timer = window.setTimeout(done, ICE_GATHER_TIMEOUT_MS);
    pc.addEventListener('icegatheringstatechange', check);
  });
}

export async function startWhip(
  stream: MediaStream,
  whipUrl: string,
  token: string,
): Promise<WhipSession> {
  const pc = new RTCPeerConnection({
    iceServers: [{ urls: 'stun:stun.l.google.com:19302' }],
  });
  for (const track of stream.getVideoTracks()) pc.addTrack(track, stream);

  let resourceUrl: string | null = null;
  let stopped = false;
  let endedCallback: (() => void) | null = null;

  try {
    await pc.setLocalDescription(await pc.createOffer());
    await waitForIce(pc);

    const response = await fetch(whipUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/sdp',
        Authorization: `Bearer ${token}`,
      },
      body: pc.localDescription?.sdp ?? '',
    });
    if (!response.ok) {
      throw new Error(`The media server refused the stream (${response.status}).`);
    }
    const location = response.headers.get('Location');
    if (location) resourceUrl = new URL(location, whipUrl).toString();
    await pc.setRemoteDescription({ type: 'answer', sdp: await response.text() });
  } catch (error) {
    pc.close();
    throw error;
  }

  pc.addEventListener('connectionstatechange', () => {
    if (stopped) return;
    if (pc.connectionState === 'failed' || pc.connectionState === 'closed') {
      endedCallback?.();
    }
  });

  return {
    onEnded: (callback) => {
      endedCallback = callback;
    },
    stop: async () => {
      stopped = true;
      pc.close();
      if (resourceUrl) {
        try {
          await fetch(resourceUrl, {
            method: 'DELETE',
            headers: { Authorization: `Bearer ${token}` },
          });
        } catch {
          // Best effort. The API also revokes the token and asks the server to drop it.
        }
      }
    },
  };
}
