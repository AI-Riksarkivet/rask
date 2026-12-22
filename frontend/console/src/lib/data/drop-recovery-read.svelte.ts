/** What a drop dialog says about recovery. Call `load` when it opens; a later call drops the answer still out. */
import { deleteProfileOf, dropRecovery, type DropRecovery } from './drop-recovery';

export class DropRecoveryRead {
	/** `null` while the profile is being read. */
	current = $state.raw<DropRecovery | null>(null);
	#generation = 0;

	async load(id: string): Promise<void> {
		const generation = ++this.#generation;
		this.current = null;
		const profile = await deleteProfileOf(id);
		if (generation === this.#generation) this.current = dropRecovery(profile, Date.now());
	}
}
