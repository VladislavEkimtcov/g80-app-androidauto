/* cplevel.h: whole-dB gain with soft-knee ceiling instead of hard clipping (0 dB is bit-exact). */
#ifndef AA_CPLEVEL_H
#define AA_CPLEVEL_H
#include <stdint.h>

#define AA_LEVEL_MAX 12

static inline float aa_level_of(int db)
{
    float g = 1.0f;
    db = db > AA_LEVEL_MAX ? AA_LEVEL_MAX : db < -AA_LEVEL_MAX ? -AA_LEVEL_MAX : db;
    for (; db > 0; db--)
        g *= 1.1220185f;
    for (; db < 0; db++)
        g /= 1.1220185f;
    return g;
}

static inline int16_t aa_level_one(int16_t s, float g)
{
    const float knee = 22000.0f, room = 32767.0f - 22000.0f;
    float y = (float)s * g, a = y < 0 ? -y : y;
    if (g > 1.0f && a > knee) {
        float t = (a - knee) / room;
        a = knee + room * t / (1.0f + t);
    }
    return (int16_t)(y < 0 ? -a : a);
}

static inline void aa_level_run(int16_t *s, int n, float g)
{
    if (g != 1.0f) {
        for (int i = 0; i < n; i++)
            s[i] = aa_level_one(s[i], g);
    }
}
#endif
