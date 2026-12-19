#ifndef DATA_DECODE_H
#define DATA_DECODE_H

#include <stdint.h>
#include <stddef.h>

/**
 * Valida el checksum CRC-8/NRSC-5 del paquete de 16 bytes de la estación.
 * msg[0..14] = datos de telemetría
 * msg[15]    = CRC-8 esperado
 */
bool check_crc(const uint8_t *msg);

#endif // DATA_DECODE_H
