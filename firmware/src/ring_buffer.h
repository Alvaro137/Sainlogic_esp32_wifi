/**
 * Bit packed ring buffer for sampling digital value on a pin
 */

#ifndef RING_BUFFER_H
#define RING_BUFFER_H

#include <Arduino.h>

#define SAMPLE_LEN 10240 // Number of bits in the ring buffer

// The digital pin to sample in the sample function
void set_sample_pin(uint8_t pin);

// Callback for timer ISR to add samples to buffer
bool sample_input(void *arg);

// How many samples are in buffer
size_t num_samples();

// Pops the oldest bit off of the buffer
bool get_next_sample();

// Clears all data from buffer
void reset_sampler();

#ifdef DEBUG_SAMPLER
// Directly access buffer for reading out one shot capture
const uint8_t *get_sample_buffer();
#endif

#endif // RING_BUFFER_H
