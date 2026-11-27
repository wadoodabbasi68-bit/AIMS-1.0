// AIMS ORBIT Unity runtime contracts and serialized profile schema.
using System;
using UnityEngine;

namespace AimsOrbit.Runtime
{

    public interface IAimsAimSink
    {
        // Implement this in your own player-aim controller. Angles are degrees:
        // X = yaw delta (right positive), Y = pitch delta (up positive).
        void ApplyAimDelta(Vector2 deltaDegrees);
    }

    [Serializable]
    public sealed class AimsAimProfile
    {
        public int schema_version = 1;
        public bool enabled = false;
        public string aim_method = "classic"; // classic | aim_ai
        public string activation_mode = "hold"; // hold | toggle
        public string activation_key = "Mouse1"; // Unity KeyCode name
        public string target_bone = "head";
        public string acquisition_mode = "engaged_or_near";
        public float fov_radius_deg = 8.0f;
        public float activation_distance_m = 35.0f;
        public float max_distance_m = 180.0f;
        public float smoothing_ms = 85.0f;
        public float max_turn_rate_deg_s = 240.0f;
        public float prediction_ms = 0.0f;
        public float ai_prediction_horizon_ms = 100.0f;
        public float ai_acceleration_weight = 0.35f;
        public float ai_velocity_smoothing = 0.55f;
        public float ai_max_lead_m = 3.0f;
        public bool require_line_of_sight = true;
        public bool sticky_target = true;
        public float lock_hysteresis_deg = 1.0f;
        public float max_sample_age_ms = 100.0f; // reserved for providers with timestamped snapshots
    }

    [Serializable]
    public sealed class AimsBoneBinding
    {
        public string semantic_key = "head";
        public Transform bone;
    }

}
