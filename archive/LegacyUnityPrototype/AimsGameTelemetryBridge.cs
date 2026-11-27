// AIMS ORBIT game-owned telemetry/config bridge.
// Attach to one scene object alongside AimsAimAssistController.
using System;
using System.Collections.Generic;
using System.Globalization;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using UnityEngine;

namespace AimsOrbit.Runtime
{
    [DefaultExecutionOrder(1100)]
    public sealed class AimsGameTelemetryBridge : MonoBehaviour
    {
        [Header("Runtime links")]
        public Camera telemetryCamera;
        public AimsAimAssistController aimController;

        [Header("Loopback transport")]
        public int telemetryPort = 38631;
        public int configPort = 38632;
        [Range(5, 120)] public int telemetryRate = 60;
        public bool sendTelemetry = true;

        private UdpClient _sender;
        private UdpClient _receiver;
        private IPEndPoint _loopback;
        private float _nextSend;
        private long _sequence;
        private AimsRuntimeSettings _settings = new AimsRuntimeSettings();
        private readonly Dictionary<string, Vector2> _projected = new Dictionary<string, Vector2>(16);
        private readonly List<string> _visibleBoneKeys = new List<string>(16);
        private readonly StringBuilder _json = new StringBuilder(8192);
        private readonly byte[] _sendBuffer = new byte[60000];
        [DllImport("kernel32.dll")]
        private static extern uint GetCurrentProcessId();

        private static readonly string[] BoneKeys = {
            "head", "neck", "upper_chest", "chest", "spine", "pelvis",
            "left_shoulder", "right_shoulder", "left_hand", "right_hand",
            "left_knee", "right_knee", "left_foot", "right_foot"
        };

        [Serializable]
        private sealed class AimsRuntimeSettings
        {
            public int schema_version = 1;
            public string type = "aims_config";
            public long config_sequence;
            public bool enabled;
            public string aim_method = "classic";
            public string activation_mode = "hold";
            public string activation_key = "Mouse1";
            public string target_bone = "head";
            public string acquisition_mode = "engaged_or_near";
            public float fov_radius_deg = 8f;
            public float activation_distance_m = 35f;
            public float max_distance_m = 180f;
            public float smoothing_ms = 85f;
            public float max_turn_rate_deg_s = 240f;
            public float prediction_ms;
            public float ai_prediction_horizon_ms = 100f;
            public float ai_acceleration_weight = 0.35f;
            public float ai_velocity_smoothing = 0.55f;
            public float ai_max_lead_m = 3f;
            public bool require_line_of_sight = true;
            public bool sticky_target = true;
            public float lock_hysteresis_deg = 1f;
            public float max_sample_age_ms = 100f;
            public bool esp_enabled;
            public bool show_boxes = true;
            public bool show_glow = true;
            public bool show_skeleton = true;
            public bool show_names = true;
            public bool show_distance = true;
            public bool show_health = true;
            public bool show_tracers;
            public bool show_fov = true;
            public bool show_allies;
        }

        private void Start()
        {
            if (telemetryCamera == null) telemetryCamera = Camera.main;
            if (aimController == null) aimController = FindObjectOfType<AimsAimAssistController>();
            try
            {
                _loopback = new IPEndPoint(IPAddress.Loopback, telemetryPort);
                _sender = new UdpClient();
                _sender.Connect(_loopback);
                _receiver = new UdpClient(configPort);
                _receiver.Client.Blocking = false;
            }
            catch (Exception ex)
            {
                Debug.LogError("AIMS ORBIT telemetry bridge could not start: " + ex.Message);
                CloseSockets();
            }
        }

        private void LateUpdate()
        {
            ReceiveConfig();
            if (!sendTelemetry || _sender == null || telemetryCamera == null) return;
            float interval = 1f / Mathf.Clamp(telemetryRate, 5, 120);
            if (Time.unscaledTime < _nextSend) return;
            _nextSend = Time.unscaledTime + interval;
            try { SendFrame(); }
            catch (Exception ex) { Debug.LogWarning("AIMS ORBIT telemetry frame dropped: " + ex.Message); }
        }

        private void ReceiveConfig()
        {
            if (_receiver == null) return;
            int drained = 0;
            while (_receiver.Available > 0 && drained++ < 8)
            {
                IPEndPoint remote = new IPEndPoint(IPAddress.Any, 0);
                byte[] bytes;
                try { bytes = _receiver.Receive(ref remote); }
                catch (SocketException) { break; }
                if (!IPAddress.IsLoopback(remote.Address)) continue;
                try
                {
                    string json = Encoding.UTF8.GetString(bytes);
                    AimsRuntimeSettings parsed = JsonUtility.FromJson<AimsRuntimeSettings>(json);
                    if (parsed == null || parsed.schema_version != 1 || parsed.type != "aims_config") continue;
                    _settings = parsed;
                    // If aim is enabled, an actual game controller must acknowledge it.
                    // ESP telemetry can still flow independently when aim is disabled.
                    bool applied = !parsed.enabled;
                    if (aimController != null)
                    {
                        AimsAimProfile profile = new AimsAimProfile();
                        profile.schema_version = 1;
                        profile.enabled = parsed.enabled;
                        profile.aim_method = parsed.aim_method;
                        profile.activation_mode = parsed.activation_mode;
                        profile.activation_key = parsed.activation_key;
                        profile.target_bone = parsed.target_bone;
                        profile.acquisition_mode = parsed.acquisition_mode;
                        profile.fov_radius_deg = parsed.fov_radius_deg;
                        profile.activation_distance_m = parsed.activation_distance_m;
                        profile.max_distance_m = parsed.max_distance_m;
                        profile.smoothing_ms = parsed.smoothing_ms;
                        profile.max_turn_rate_deg_s = parsed.max_turn_rate_deg_s;
                        profile.prediction_ms = parsed.prediction_ms;
                        profile.ai_prediction_horizon_ms = parsed.ai_prediction_horizon_ms;
                        profile.ai_acceleration_weight = parsed.ai_acceleration_weight;
                        profile.ai_velocity_smoothing = parsed.ai_velocity_smoothing;
                        profile.ai_max_lead_m = parsed.ai_max_lead_m;
                        profile.require_line_of_sight = parsed.require_line_of_sight;
                        profile.sticky_target = parsed.sticky_target;
                        profile.lock_hysteresis_deg = parsed.lock_hysteresis_deg;
                        profile.max_sample_age_ms = parsed.max_sample_age_ms;
                        applied = aimController.ApplyRuntimeProfile(profile);
                    }
                    string ack = "{\"type\":\"aims_config_ack\",\"config_sequence\":" + parsed.config_sequence +
                        ",\"ok\":" + (applied ? "true" : "false") + "}";
                    byte[] ackBytes = Encoding.UTF8.GetBytes(ack);
                    _receiver.Send(ackBytes, ackBytes.Length, remote);
                }
                catch (Exception ex) { Debug.LogWarning("AIMS ORBIT config ignored: " + ex.Message); }
            }
        }

        private void SendFrame()
        {
            int width = Screen.width;
            int height = Screen.height;
            Camera cam = telemetryCamera;
            Vector3 camPosition = cam.transform.position;
            StringBuilder json = _json;
            json.Length = 0;
            json.Append("{\"type\":\"aims_frame\",\"pid\":")
                .Append(GetCurrentProcessId())
                .Append(",\"sequence\":").Append(++_sequence)
                .Append(",\"timestamp\":").Append(F((DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds))
                .Append(",\"screen_width\":").Append(width)
                .Append(",\"screen_height\":").Append(height)
                .Append(",\"camera_fov_deg\":").Append(F(cam.fieldOfView))
                .Append(",\"entities\":[");

            IReadOnlyList<AimsTargetCharacter> actors = AimsTargetCharacter.ActiveCharacters;
            bool firstEntity = true;
            for (int i = 0; i < actors.Count; i++)
            {
                AimsTargetCharacter actor = actors[i];
                if (actor == null || !actor.isAlive) continue;
                if (!actor.isEnemy && !_settings.show_allies) continue;
                Vector3 rootWorld = actor.transform.position;
                Vector3 rootScreen;
                if (!TryProject(cam, rootWorld, height, out rootScreen)) continue;
                float distance = Vector3.Distance(camPosition, rootWorld);

                _projected.Clear();
                _visibleBoneKeys.Clear();
                for (int b = 0; b < BoneKeys.Length; b++)
                {
                    string key = BoneKeys[b];
                    Transform bone = actor.GetBone(key);
                    if (bone == null) continue;
                    Vector3 screen;
                    if (!TryProject(cam, bone.position, height, out screen)) continue;
                    _projected[key] = new Vector2(screen.x, screen.y);
                    _visibleBoneKeys.Add(key);
                }

                Vector2 head = Vector2.zero;
                bool hasHead = _projected.TryGetValue("head", out head);
                float left = float.MaxValue, top = float.MaxValue, right = float.MinValue, bottom = float.MinValue;
                for (int b = 0; b < _visibleBoneKeys.Count; b++)
                {
                    Vector2 point = _projected[_visibleBoneKeys[b]];
                    if (point.x < left) left = point.x;
                    if (point.x > right) right = point.x;
                    if (point.y < top) top = point.y;
                    if (point.y > bottom) bottom = point.y;
                }
                if (_visibleBoneKeys.Count >= 2)
                {
                    float boxHeight = Mathf.Max(16f, bottom - top);
                    float boxWidth = Mathf.Max(14f, right - left);
                    if (boxWidth < boxHeight * 0.22f) boxWidth = boxHeight * 0.42f;
                    float centerX = (left + right) * 0.5f;
                    left = centerX - boxWidth * 0.5f;
                    right = centerX + boxWidth * 0.5f;
                    top -= boxHeight * 0.04f;
                    bottom += boxHeight * 0.04f;
                }
                else
                {
                    float approximateHeight = Mathf.Clamp(900f / Mathf.Max(1f, distance), 24f, height * 0.8f);
                    left = rootScreen.x - approximateHeight * 0.22f;
                    right = rootScreen.x + approximateHeight * 0.22f;
                    top = rootScreen.y - approximateHeight;
                    bottom = rootScreen.y;
                }

                if (!firstEntity) json.Append(',');
                firstEntity = false;
                json.Append("{\"id\":\"").Append(E(string.IsNullOrEmpty(actor.entityId) ? actor.GetInstanceID().ToString() : actor.entityId))
                    .Append("\",\"name\":\"").Append(E(string.IsNullOrEmpty(actor.displayName) ? "Player" : actor.displayName))
                    .Append("\",\"enemy\":").Append(actor.isEnemy ? "true" : "false")
                    .Append(",\"alive\":").Append(actor.isAlive ? "true" : "false")
                    .Append(",\"visible\":").Append(actor.isVisible ? "true" : "false")
                    .Append(",\"distance_m\":").Append(F(distance))
                    .Append(",\"root\":[").Append(F(rootScreen.x)).Append(',').Append(F(rootScreen.y)).Append(']');
                if (hasHead) json.Append(",\"head\":[").Append(F(head.x)).Append(',').Append(F(head.y)).Append(']');
                json.Append(",\"bounds\":[").Append(F(left)).Append(',').Append(F(top)).Append(',').Append(F(right)).Append(',').Append(F(bottom)).Append(']');
                json.Append(",\"bones\":{");
                for (int b = 0; b < _visibleBoneKeys.Count; b++)
                {
                    if (b > 0) json.Append(',');
                    string key = _visibleBoneKeys[b];
                    Vector2 value = _projected[key];
                    json.Append('\"').Append(E(key)).Append("\":[").Append(F(value.x)).Append(',').Append(F(value.y)).Append(']');
                }
                json.Append('}');
                if (actor.hasHealthData)
                    json.Append(",\"health\":").Append(F(Mathf.Max(0f, actor.health)))
                        .Append(",\"health_max\":").Append(F(Mathf.Max(0.01f, actor.maxHealth)));
                json.Append('}');
            }
            json.Append("]}");
            string payload = json.ToString();
            int byteCount = Encoding.UTF8.GetByteCount(payload);
            if (byteCount > _sendBuffer.Length) return;
            byteCount = Encoding.UTF8.GetBytes(payload, 0, payload.Length, _sendBuffer, 0);
            _sender.Send(_sendBuffer, byteCount);
        }

        private static bool TryProject(Camera cam, Vector3 world, int screenHeight, out Vector3 point)
        {
            point = cam.WorldToScreenPoint(world);
            if (point.z <= 0.01f || float.IsNaN(point.x) || float.IsNaN(point.y) ||
                float.IsInfinity(point.x) || float.IsInfinity(point.y)) return false;
            point.y = screenHeight - point.y;
            return true;
        }

        private static string F(float value) { return value.ToString("0.###", CultureInfo.InvariantCulture); }
        private static string E(string value)
        {
            if (string.IsNullOrEmpty(value)) return string.Empty;
            return value.Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("\n", "\\n").Replace("\r", "\\r");
        }

        private void OnDestroy() { CloseSockets(); }
        private void CloseSockets()
        {
            if (_receiver != null) { _receiver.Close(); _receiver = null; }
            if (_sender != null) { _sender.Close(); _sender = null; }
        }
    }
}
