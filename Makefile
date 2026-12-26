# We use a branch of Speckle (https://github.com/ccelio/Speckle) to cross
# compile the binaries for SPEC2026. These can be compiled locally on a machine
# with the Spec installation, and the overlay directories
# ($SPECKLE_DIR/build/overlay) can be moved to the run machine.

# Default to the submodule
SPECKLE_DIR ?= speckle
# Default to ref input size for SPEC26
INPUT ?= ref
# Thread/hart count baked into the generated benchmark commands (see
# speckle/README.md); match it to the target machine.
THREADS ?= 4
PYTHON ?= python3
# INPUT defaults to ref for builds. Checks infer the input size from results
# unless the caller explicitly supplies INPUT or CHECK_INPUT.
CHECK_INPUT ?= $(if $(filter file default undefined,$(origin INPUT)),auto,$(INPUT))

#TODO: Provide runscripts for fp{speed, rate}
spec26_suites = intrate intspeed
spec26_rootfs_dirs = $(patsubst %, spec26-%, $(spec26_suites))

$(SPECKLE_DIR)/build/overlay/%/$(INPUT): \
	marshal-configs/spec26-settings.sh \
	$(SPECKLE_DIR)/gen_binaries.sh \
	$(SPECKLE_DIR)/riscv.cfg \
	$(SPECKLE_DIR)/host.cfg
	cd $(SPECKLE_DIR) && ./gen_binaries.sh --compile --suite $* --input $(INPUT) --threads $(THREADS)

# NB: static pattern rule, not 'spec26-%:' — implicit pattern rules are
# never applied to .PHONY targets, so a plain pattern rule silently no-ops
$(spec26_rootfs_dirs): spec26-%: $(SPECKLE_DIR)/build/overlay/%/$(INPUT)
	python3 $(SPECKLE_DIR)/generate_run_scripts.py --suite $* --input $(INPUT)

clean:
	rm -rf $(SPECKLE_DIR)/build

check:
	@$(PYTHON) check-results.py --test "$(TEST)" --output "$(OUTPUT)" --input "$(CHECK_INPUT)" $(if $(SPEC_DIR),--spec-dir "$(SPEC_DIR)") $(if $(COPY),--copy "$(COPY)")

check-run:
	@$(PYTHON) check-run.py "$(RUN)" $(if $(SPEC_DIR),--spec-dir "$(SPEC_DIR)") $(if $(SUITE),--suite "$(SUITE)") $(if $(filter-out auto,$(CHECK_INPUT)),--input "$(CHECK_INPUT)")

.PHONY: $(spec26_rootfs_dirs) clean check check-run
.PRECIOUS: $(SPECKLE_DIR)/build/overlay/%/$(INPUT)
